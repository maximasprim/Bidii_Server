"""Campaigns shown to staff on the Campaigns page of the Surveys area. Pure helpers; the routes live in admin_performance_surveys."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.models.performance_survey import Survey, SurveyCampaign, SurveyInvite
from app.services import performance_survey as sv

THEMES = ("ember", "blue", "green", "purple", "rose", "slate")


class CampaignError(ValueError):
    pass


def clean_link(label: str | None, url: str | None) -> tuple[str | None, str | None]:
    """A button needs both a label and an address. Only an address inside this system ("/admin/...") or a secure https address is accepted."""
    label, url = (label or "").strip() or None, (url or "").strip() or None
    if not label and not url:
        return None, None
    if not label or not url:
        raise CampaignError("A button needs both its words and its address.")
    if not ((url.startswith("/") and not url.startswith("//")) or url.startswith("https://")) or any(c in url for c in " \t\r\n<>\"'") :
        raise CampaignError("The button address must start with / (a page in this system) or https://.")
    return label[:40], url[:300]


def clean(db: Session, d: dict[str, Any]) -> dict[str, Any]:
    """Checks and tidies the fields HR typed. Returns what to store."""
    title = " ".join((d.get("title") or "").split())
    if len(title) < 3:
        raise CampaignError("Give the campaign a title (at least 3 letters).")
    if d.get("theme") not in THEMES:
        raise CampaignError("Pick one of the colours offered.")
    starts, ends = d.get("starts_on"), d.get("ends_on")
    if starts and ends and ends < starts:
        raise CampaignError("The end date can't be before the start date.")
    sid = d.get("survey_id") or None
    if sid and db.get(Survey, sid) is None:
        raise CampaignError("That survey no longer exists.")
    try:
        audience = sv.validate_audience(d.get("audience") if d.get("audience") is not None else {"all": True})
    except sv.SurveyError as exc:
        raise CampaignError(str(exc)) from exc
    if sv.audience_is_empty(audience):
        raise CampaignError("Choose who should see this campaign.")
    label, url = clean_link(d.get("link_label"), d.get("link_url"))
    return {
        "title": title, "summary": (d.get("summary") or "").strip()[:300] or None, "body": (d.get("body") or "").strip()[:4000] or None,
        "theme": d["theme"], "pinned": bool(d.get("pinned")), "notify": bool(d.get("notify", True)), "starts_on": starts, "ends_on": ends,
        "audience": audience, "survey_id": sid, "link_label": label, "link_url": url,
    }


def state(c: SurveyCampaign, today: date | None = None) -> str:
    """draft | scheduled (published, not started) | live | ended."""
    today = today or date.today()
    if c.status != "published":
        return "draft"
    if c.starts_on and c.starts_on > today:
        return "scheduled"
    if c.ends_on and c.ends_on < today:
        return "ended"
    return "live"


def ready_to_publish(c: SurveyCampaign, has_media: bool = False) -> None:
    if not (c.summary or c.body or has_media):
        raise CampaignError("Write a short summary or a message, or add a picture, before publishing.")


def survey_state(db: Session, c: SurveyCampaign, profile_id: str | None) -> dict[str, Any] | None:
    """What the linked survey means for THIS person: todo / done / closed, or nothing if they weren't asked."""
    if not c.survey_id or profile_id is None:
        return None
    s = db.get(Survey, c.survey_id)
    inv = db.query(SurveyInvite).filter_by(survey_id=c.survey_id, profile_id=profile_id).first() if s else None
    if s is None or inv is None or s.status == "draft":
        return None
    closed = sv.effective_status(s) == "closed"
    st = "done" if inv.status == "submitted" else "closed" if closed else "todo"
    return {"id": s.id, "title": s.title, "state": st, "closes_on": s.closes_on.isoformat() if s.closes_on else None}


def sees(db: Session, c: SurveyCampaign, profile_id: str | None, cache: dict[str, set[str]] | None = None) -> bool:
    """Everyone sees an "everyone" campaign (even a login with no staff profile). A chosen audience is matched on the staff profile."""
    a = c.audience or {}
    if a.get("all") and not a.get("exclude_profile_ids"):
        return True
    if profile_id is None:
        return False
    if cache is not None and c.id in cache:
        return profile_id in cache[c.id]
    people, _ = sv.resolve_audience(db, a)
    ids = {p.id for p in people}
    if cache is not None:
        cache[c.id] = ids
    return profile_id in ids
