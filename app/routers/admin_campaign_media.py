"""
Campaign pictures, videos, winners and poster ideas. Included into the surveys router (see admin_performance_surveys), so every path here
sits under /api/admin/performance/surveys/campaigns/{id}/...

HR / admin ("surveys.manage"): add / caption / remove media, add / edit / remove winners, ask for poster ideas.
Staff: GET a file of a campaign they are allowed to see (the same rule as the Campaigns tab).
"""

from __future__ import annotations

from typing import Any

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.performance_survey import SurveyCampaign, SurveyCampaignMedia, SurveyCampaignRound, SurveyCampaignRoundWinner, SurveyCampaignWinner
from app.services import performance_survey as sv
from app.services.internal_notifications import notify
from app.services import campaign_media as cm, campaign_posters, performance_upload as upload, survey_campaigns as camp
from app.services.auth import get_current_admin
from app.services.performance_config import log_audit
from app.services.performance_permissions import has_capability, needs
from app.services.performance_ratelimit import rate_limited
from app.services.performance_scope import get_performance_scope

from app.services.performance_storage import StorageError as _StorageError

router = APIRouter()
manage = needs("surveys.manage")
upload_limit = Depends(rate_limited("campaign-upload", limit=40, window_seconds=3600))
ai_limit = Depends(rate_limited("campaign-ai", limit=10, window_seconds=3600))


def _campaign(db: Session, cid: str) -> SurveyCampaign:
    c = db.get(SurveyCampaign, cid)
    if c is None:
        raise HTTPException(status_code=404, detail="That campaign wasn't found.")
    return c


def _clean(text: str | None, limit: int) -> str | None:
    t = " ".join("".join(ch for ch in (text or "") if ch.isprintable()).split())
    return t[:limit] or None


class WinnerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=120)
    award: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=300)
    round_id: str | None = Field(default=None, max_length=36)


class RoundBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=2, max_length=80)
    kind: str = Field(default="period", pattern="^(period|final)$")


class RenameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=2, max_length=80)


class CaptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caption: str | None = Field(default=None, max_length=200)


@router.post("/campaigns/{campaign_id}/media", dependencies=[manage, upload_limit], status_code=201)
async def add_media(campaign_id: str, request: Request, winner_id: str | None = Query(default=None, max_length=36), caption: str | None = Query(default=None, max_length=200),
                    admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    c = _campaign(db, campaign_id)
    winner = None
    if winner_id:
        winner = db.get(SurveyCampaignWinner, winner_id)
        if winner is None or winner.campaign_id != c.id:
            raise HTTPException(status_code=404, detail="That winner wasn't found.")
    mine = db.query(SurveyCampaignMedia).filter_by(campaign_id=c.id, winner_id=winner_id) if winner else db.query(SurveyCampaignMedia).filter_by(campaign_id=c.id, winner_id=None)
    if winner and mine.count() >= cm.MAX_WINNER_PHOTOS:
        raise HTTPException(status_code=422, detail=f"A winner can have up to {cm.MAX_WINNER_PHOTOS} photos.")
    if not winner and mine.count() >= cm.MAX_GALLERY:
        raise HTTPException(status_code=422, detail=f"A campaign can have up to {cm.MAX_GALLERY} pictures and videos. Remove one first.")
    data = await upload.read_limited(request.stream(), max_bytes=cm.MAX_BYTES, declared_length=request.headers.get("content-length"))
    kind = cm.sniff(data)
    if kind == "image":
        data, thumb = cm.process_image(data)
        ext, label = "webp", "image"
    else:
        if winner:
            raise HTTPException(status_code=422, detail="Winners carry photos. Add the video to the campaign itself.")
        if mine.filter_by(kind="video").count() >= cm.MAX_GALLERY_VIDEOS:
            raise HTTPException(status_code=422, detail=f"A campaign can have up to {cm.MAX_GALLERY_VIDEOS} videos.")
        ext, label = kind, "video"
    path = cm.new_path(c.id, ext)
    try:
        cm.put(path, data, ext)
        if label == "image":
            cm.put(cm.thumb_path(path) or "", thumb, "webp")
    except _StorageError as exc:
        cm.remove(path)  # type: ignore[attr-defined]
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    last = db.query(func.max(SurveyCampaignMedia.position)).filter_by(campaign_id=c.id).scalar() or 0
    m = SurveyCampaignMedia(campaign_id=c.id, winner_id=winner.id if winner else None, kind=label, path=path, content_type=cm._CT[ext], size_bytes=len(data), caption=_clean(caption, 200), position=last + 1)  # noqa: SLF001
    db.add(m)
    db.commit()
    log_audit(db, admin.username, "campaign.media_added", "survey_campaign", c.id, {"kind": label, "winner": bool(winner)})
    return cm.media_json(m)


def _media(db: Session, cid: str, mid: str) -> SurveyCampaignMedia:
    m = db.get(SurveyCampaignMedia, mid)
    if m is None or m.campaign_id != cid:
        raise HTTPException(status_code=404, detail="That file wasn't found.")
    return m


class LinkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=300)
    caption: str | None = Field(default=None, max_length=200)


@router.post("/campaigns/{campaign_id}/media-link", dependencies=[manage], status_code=201)
def add_video_link(campaign_id: str, body: LinkBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """A YouTube, Vimeo or Google Drive video: only the address is kept, so it costs no storage."""
    c = _campaign(db, campaign_id)
    if db.query(SurveyCampaignMedia).filter_by(campaign_id=c.id, winner_id=None).count() >= cm.MAX_GALLERY:
        raise HTTPException(status_code=422, detail=f"A campaign can have up to {cm.MAX_GALLERY} pictures and videos. Remove one first.")
    url = cm.clean_video_link(body.url)
    last = db.query(func.max(SurveyCampaignMedia.position)).filter_by(campaign_id=c.id).scalar() or 0
    m = SurveyCampaignMedia(campaign_id=c.id, kind="link", path=url, content_type="text/uri-list", size_bytes=0, caption=_clean(body.caption, 200), position=last + 1)
    db.add(m)
    db.commit()
    log_audit(db, admin.username, "campaign.media_added", "survey_campaign", c.id, {"kind": "link"})
    return cm.media_json(m)


@router.put("/campaigns/{campaign_id}/media/{media_id}", dependencies=[manage])
def caption_media(campaign_id: str, media_id: str, body: CaptionBody, db: Session = Depends(get_db)) -> dict[str, Any]:
    m = _media(db, campaign_id, media_id)
    m.caption = _clean(body.caption, 200)
    db.commit()
    return cm.media_json(m)


@router.delete("/campaigns/{campaign_id}/media/{media_id}", dependencies=[manage])
def delete_media(campaign_id: str, media_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    c = _campaign(db, campaign_id)
    m = _media(db, c.id, media_id)
    path = m.path
    db.delete(m)
    db.flush()
    if c.status == "published":
        try:
            camp.ready_to_publish(c, cm.has_media(db, c.id))
        except camp.CampaignError as exc:
            db.rollback()
            raise HTTPException(status_code=422, detail="A live campaign needs a summary, a message or a picture. Unpublish it first, or add text.") from exc
    db.commit()
    cm.remove(path)
    log_audit(db, admin.username, "campaign.media_removed", "survey_campaign", c.id)
    return {"message": "Removed."}


def _can_view(db: Session, admin: AdminUser, c: SurveyCampaign) -> bool:
    if has_capability(db, admin.role, "surveys.manage"):
        return True
    if not has_capability(db, admin.role, "surveys.take") or c.status != "published":
        return False
    state = camp.state(c)
    if not (state == "live" or (state == "ended" and cm.in_winners_window(c) and cm.has_winners(db, c.id, staff=True))):
        return False
    return camp.sees(db, c, get_performance_scope(admin, db).own_profile_id)


def _staff_may_see_media(db: Session, admin: AdminUser, m: SurveyCampaignMedia) -> bool:
    """Photos of a winner in a round that isn't announced yet are for HR only."""
    return has_capability(db, admin.role, "surveys.manage") or m.winner_id is None or cm.winner_visible(db, m.winner_id)


@router.get("/campaigns/{campaign_id}/media/{media_id}/url")
def media_url(campaign_id: str, media_id: str, size: str = Query(default="full", pattern="^(full|thumb)$"), admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """A short-lived link straight to the file in storage (pictures from its CDN, videos streamed with seeking). Same access rule as the file itself."""
    c = db.get(SurveyCampaign, campaign_id)
    if c is None or not _can_view(db, admin, c):
        raise HTTPException(status_code=404, detail="That file wasn't found.")
    m = _media(db, c.id, media_id)
    if not _staff_may_see_media(db, admin, m):
        raise HTTPException(status_code=404, detail="That file wasn't found.")
    if m.kind == "link":
        return {"url": m.path, "external": True, "expires_in": None}
    path = (cm.thumb_path(m.path) if size == "thumb" and m.kind == "image" else None) or m.path  # an older picture with no thumbnail serves the full one
    try:
        url = cm.signed_url(path)
    except _StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"url": url, "external": False, "expires_in": cm.SIGNED_URL_SECONDS}


@router.get("/campaigns/{campaign_id}/media/{media_id}")
def get_media(campaign_id: str, media_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> Response:
    c = db.get(SurveyCampaign, campaign_id)
    if c is None or not _can_view(db, admin, c):
        raise HTTPException(status_code=404, detail="That file wasn't found.")  # same answer for missing and not yours
    m = _media(db, c.id, media_id)
    if not _staff_may_see_media(db, admin, m):
        raise HTTPException(status_code=404, detail="That file wasn't found.")
    try:
        data = cm.get(m.path)
    except _StorageError as exc:  # type: ignore[attr-defined]
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(data, media_type=m.content_type, headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"})


# ---- winners -------------------------------------------------------------------------------------------------------


def _round(db: Session, cid: str, rid: str) -> SurveyCampaignRound:
    r = db.get(SurveyCampaignRound, rid)
    if r is None or r.campaign_id != cid:
        raise HTTPException(status_code=404, detail="That round wasn't found.")
    return r


def _place(db: Session, winner_id: str, round_id: str | None) -> None:
    link = db.get(SurveyCampaignRoundWinner, winner_id)
    if round_id is None:
        if link is not None:
            db.delete(link)
    elif link is None:
        db.add(SurveyCampaignRoundWinner(winner_id=winner_id, round_id=round_id))
    else:
        link.round_id = round_id


def _winner_json(db: Session, w: SurveyCampaignWinner) -> dict[str, Any]:
    link = db.get(SurveyCampaignRoundWinner, w.id)
    return {"id": w.id, "name": w.name, "award": w.award, "note": w.note, "round_id": link.round_id if link else None, "photos": []}


@router.post("/campaigns/{campaign_id}/winners", dependencies=[manage], status_code=201)
def add_winner(campaign_id: str, body: WinnerBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    c = _campaign(db, campaign_id)
    if body.round_id:
        _round(db, c.id, body.round_id)
        in_group = db.query(SurveyCampaignRoundWinner).filter_by(round_id=body.round_id).count()
    else:
        in_group = db.query(SurveyCampaignWinner).filter_by(campaign_id=c.id).count() - db.query(SurveyCampaignRoundWinner).join(SurveyCampaignRound, SurveyCampaignRound.id == SurveyCampaignRoundWinner.round_id).filter(SurveyCampaignRound.campaign_id == c.id).count()
    if in_group >= cm.MAX_WINNERS:
        raise HTTPException(status_code=422, detail=f"A round can list up to {cm.MAX_WINNERS} winners.")
    last = db.query(func.max(SurveyCampaignWinner.position)).filter_by(campaign_id=c.id).scalar() or 0
    w = SurveyCampaignWinner(campaign_id=c.id, name=_clean(body.name, 120) or "", award=_clean(body.award, 120), note=_clean(body.note, 300), position=last + 1)
    if len(w.name) < 2:
        raise HTTPException(status_code=422, detail="Enter the winner's name.")
    db.add(w)
    db.flush()
    _place(db, w.id, body.round_id)
    db.commit()
    log_audit(db, admin.username, "campaign.winner_added", "survey_campaign", c.id)
    return _winner_json(db, w)


def _winner(db: Session, cid: str, wid: str) -> SurveyCampaignWinner:
    w = db.get(SurveyCampaignWinner, wid)
    if w is None or w.campaign_id != cid:
        raise HTTPException(status_code=404, detail="That winner wasn't found.")
    return w


@router.put("/campaigns/{campaign_id}/winners/{winner_id}", dependencies=[manage])
def edit_winner(campaign_id: str, winner_id: str, body: WinnerBody, db: Session = Depends(get_db)) -> dict[str, Any]:
    w = _winner(db, campaign_id, winner_id)
    name = _clean(body.name, 120) or ""
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Enter the winner's name.")
    if body.round_id:
        _round(db, campaign_id, body.round_id)
    w.name, w.award, w.note = name, _clean(body.award, 120), _clean(body.note, 300)
    _place(db, w.id, body.round_id)  # also moves a winner between rounds
    db.commit()
    return _winner_json(db, w)


def _drop_winner(db: Session, w: SurveyCampaignWinner) -> None:
    for m in db.query(SurveyCampaignMedia).filter_by(campaign_id=w.campaign_id, winner_id=w.id).all():
        cm.remove(m.path)
        db.delete(m)
    link = db.get(SurveyCampaignRoundWinner, w.id)
    if link is not None:
        db.delete(link)
    db.delete(w)


@router.delete("/campaigns/{campaign_id}/winners/{winner_id}", dependencies=[manage])
def delete_winner(campaign_id: str, winner_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    _drop_winner(db, _winner(db, campaign_id, winner_id))
    db.commit()
    log_audit(db, admin.username, "campaign.winner_removed", "survey_campaign", campaign_id)
    return {"message": "Removed."}


# ---- rounds: months / periods and the final winners -------------------------------------------------------------------


def _round_json(r: SurveyCampaignRound) -> dict[str, Any]:
    return {"id": r.id, "label": r.label, "kind": r.kind, "announced": r.announced_at is not None}


@router.post("/campaigns/{campaign_id}/rounds", dependencies=[manage], status_code=201)
def add_round(campaign_id: str, body: RoundBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    c = _campaign(db, campaign_id)
    label = _clean(body.label, 80) or ""
    if len(label) < 2:
        raise HTTPException(status_code=422, detail="Give the round a name, such as a month.")
    rows = db.query(SurveyCampaignRound).filter_by(campaign_id=c.id).all()
    if len(rows) >= cm.MAX_ROUNDS:
        raise HTTPException(status_code=422, detail=f"A campaign can have up to {cm.MAX_ROUNDS} rounds.")
    if body.kind == "final" and any(r.kind == "final" for r in rows):
        raise HTTPException(status_code=422, detail="This campaign already has its final winners round.")
    if any(r.label.lower() == label.lower() for r in rows):
        raise HTTPException(status_code=422, detail="There is already a round with that name.")
    # a new round goes to the top of the list (the newest first); HR can drag it elsewhere
    r = SurveyCampaignRound(campaign_id=c.id, label=label, kind=body.kind, position=min((x.position for x in rows), default=1) - 1)
    db.add(r)
    db.commit()
    log_audit(db, admin.username, "campaign.round_added", "survey_campaign", c.id, {"kind": r.kind})
    return {**_round_json(r), "winners": []}


class OrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[str] = Field(min_length=1, max_length=cm.MAX_ROUNDS)


@router.put("/campaigns/{campaign_id}/rounds/order", dependencies=[manage])  # declared before /rounds/{round_id} so "order" is never read as an id
def reorder_rounds(campaign_id: str, body: OrderBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The order staff see the rounds in (the final winners always come first). Send every round's id, in the order wanted."""
    c = _campaign(db, campaign_id)
    rows = {r.id: r for r in db.query(SurveyCampaignRound).filter_by(campaign_id=c.id).all()}
    if len(set(body.ids)) != len(body.ids) or set(body.ids) != set(rows):
        raise HTTPException(status_code=422, detail="The list of rounds has changed. Reload the page and try again.")
    for i, rid in enumerate(body.ids):
        rows[rid].position = i
    db.commit()
    log_audit(db, admin.username, "campaign.rounds_reordered", "survey_campaign", c.id)
    return {"ids": body.ids}


@router.put("/campaigns/{campaign_id}/rounds/{round_id}", dependencies=[manage])
def rename_round(campaign_id: str, round_id: str, body: RenameBody, db: Session = Depends(get_db)) -> dict[str, Any]:
    r = _round(db, campaign_id, round_id)
    label = _clean(body.label, 80) or ""
    if len(label) < 2:
        raise HTTPException(status_code=422, detail="Give the round a name, such as a month.")
    if any(x.id != r.id and x.label.lower() == label.lower() for x in db.query(SurveyCampaignRound).filter_by(campaign_id=campaign_id).all()):
        raise HTTPException(status_code=422, detail="There is already a round with that name.")
    r.label = label
    db.commit()
    return _round_json(r)


@router.delete("/campaigns/{campaign_id}/rounds/{round_id}", dependencies=[manage])
def delete_round(campaign_id: str, round_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    """Removes the round together with its winners and their photos."""
    r = _round(db, campaign_id, round_id)
    for link in db.query(SurveyCampaignRoundWinner).filter_by(round_id=r.id).all():
        w = db.get(SurveyCampaignWinner, link.winner_id)
        if w is not None:
            _drop_winner(db, w)
    db.flush()
    db.delete(r)
    db.commit()
    log_audit(db, admin.username, "campaign.round_removed", "survey_campaign", campaign_id)
    return {"message": "Removed."}


@router.post("/campaigns/{campaign_id}/rounds/{round_id}/announce", dependencies=[manage])
def announce_round(campaign_id: str, round_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Shows the round's winners to staff. The bell goes out once per round, and only if the campaign itself is published."""
    c = _campaign(db, campaign_id)
    r = _round(db, c.id, round_id)
    if db.query(SurveyCampaignRoundWinner).filter_by(round_id=r.id).count() == 0:
        raise HTTPException(status_code=422, detail="Add at least one winner to this round before announcing it.")
    first = r.announced_at is None
    notified = 0
    if first:
        r.announced_at = datetime.now(timezone.utc)
        if c.status == "published" and c.notify:
            people, _ = sv.resolve_audience(db, c.audience or {"all": True})
            for p in people:
                if p.admin_user_id:
                    notify(db, recipient_admin_id=p.admin_user_id, message=f'Winners announced: {r.label} for "{c.title}". Open Surveys, then Campaigns, to see them.', link_path="/admin/my-performance/surveys?tab=campaigns")
                    notified += 1
    db.commit()
    log_audit(db, admin.username, "campaign.round_announced", "survey_campaign", c.id, {"notified": notified})
    return {**_round_json(r), "notified": notified}


@router.post("/campaigns/{campaign_id}/rounds/{round_id}/unannounce", dependencies=[manage])
def unannounce_round(campaign_id: str, round_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    r = _round(db, campaign_id, round_id)
    r.announced_at = None
    db.commit()
    log_audit(db, admin.username, "campaign.round_unannounced", "survey_campaign", campaign_id)
    return _round_json(r)


# ---- poster ideas --------------------------------------------------------------------------------------------------


@router.post("/campaigns/{campaign_id}/poster-ideas", dependencies=[manage, ai_limit])
def poster_ideas(campaign_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Three poster wordings and looks. The AI suggests; nothing is saved until HR draws and keeps one."""
    return campaign_posters.suggest(_campaign(db, campaign_id))
