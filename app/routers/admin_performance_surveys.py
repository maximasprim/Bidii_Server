"""
Staff Performance - staff surveys.  Prefix /api/admin/performance/surveys

HR / admin (permission "surveys.manage"):
  POST   ""                      create a draft            GET ""                  list
  GET    /{id}                   one survey in full        PUT /{id}               edit (questions lock once someone has answered)
  POST   /{id}/duplicate         copy as a new draft       DELETE /{id}            delete
  POST   /{id}/status            open | closed             POST /{id}/sync         add people who now match the audience
  POST   /audience-preview       who would be asked        GET /{id}/participation who has / hasn't answered (never the answers)
  GET    /{id}/results           summary (anonymous surveys hide small groups)
  GET    /{id}/results.csv       the same figures as a CSV file
  POST   /{id}/remind            nudge people who haven't answered (bell + email, once a day)
  GET    /campaigns/mine         the live campaigns I may see (staff Campaigns tab)
  (campaign pictures, videos, winners and poster ideas: see admin_campaign_media)
  GET/POST /campaigns            list / create campaigns      GET/PUT/DELETE /campaigns/{id}      POST /campaigns/{id}/status  publish or unpublish
  GET    /templates              starter surveys            POST /from-template   new draft from a template
  GET/PUT /templates/{id}        read / edit a template (built-in ones too)    DELETE /templates/{id} delete, or restore a built-in original
  POST   /{id}/save-template     keep these questions        DELETE /templates/{id} remove a saved template
Staff (any signed-in person with a performance profile):
  GET    /mine                   surveys I've been asked to do        GET /mine/count   how many are waiting (sidebar badge)
  GET    /mine/{id}              the questions            POST /mine/{id}/submit   my answers (once)

Nothing here feeds a score, rating or improvement plan. Audit entries carry ids and counts only, never an answer.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.performance import StaffProfile
from app.models.performance_survey import Survey, SurveyCampaign, SurveyInvite, SurveyReminder, SurveyResponse, SurveyTemplate
from app.routers.admin_performance import my_access
from app.routers.admin_campaign_media import router as _campaign_media_router
from app.services import campaign_media as cmedia, performance_channels, survey_campaigns as camp, survey_templates
from app.services import performance_survey as sv
from app.services.auth import get_current_admin
from app.services.internal_notifications import notify
from app.services.performance_config import log_audit
from app.services.performance_permissions import needs
from app.services.performance_scope import get_performance_scope

router = APIRouter(prefix="/api/admin/performance/surveys", tags=["admin-performance-surveys"])
manage = needs("surveys.manage")
_NOT_FOUND = HTTPException(status_code=404, detail="That survey wasn't found.")
MY_PAGE = "/admin/my-performance/surveys"
take = needs("surveys.take")  # the "Answer staff surveys" permission (on for everyone unless a role is unticked)


class SurveyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=3, max_length=150)
    topic: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=3000)
    anonymous: bool = True
    min_group: int = Field(default=5, ge=3, le=50)
    closes_on: date | None = None
    audience: dict[str, Any] = Field(default_factory=dict)
    questions: list[dict[str, Any]] = Field(default_factory=list, max_length=sv.MAX_QUESTIONS)


class StatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: Literal["open", "closed"]


class AudienceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    audience: dict[str, Any] = Field(default_factory=dict)


class SubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: dict[str, Any]


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


def _get(db: Session, sid: str) -> Survey:
    s = db.get(Survey, sid)
    if s is None:
        raise _NOT_FOUND
    return s


def _summary(db: Session, s: Survey) -> dict[str, Any]:
    return {
        "id": s.id, "title": s.title, "topic": s.topic, "status": sv.effective_status(s), "anonymous": s.anonymous,
        "closes_on": s.closes_on.isoformat() if s.closes_on else None, "questions": len(sv.answerable(s.questions or [])),
        "created_at": s.created_at.isoformat() if s.created_at else None, **sv.progress(db, s),
    }


def _full(db: Session, s: Survey) -> dict[str, Any]:
    return {**_summary(db, s), "stored_status": s.status, "description": s.description, "min_group": s.min_group, "audience": s.audience or {},
            "survey_questions": s.questions or [], "locked": sv.response_count(db, s) > 0}


def _clean(body: SurveyBody) -> dict[str, Any]:
    try:
        return {
            "title": " ".join(body.title.split()), "topic": (body.topic or "").strip() or None, "description": (body.description or "").strip() or None,
            "anonymous": body.anonymous, "min_group": body.min_group, "closes_on": body.closes_on,
            "audience": sv.validate_audience(body.audience), "questions": sv.validate_questions(body.questions),
        }
    except sv.SurveyError as exc:
        raise _bad(exc) from exc


# ---- staff: the surveys I've been asked to do (declared first so "mine" is never read as a survey id) --------------------


def _my_profile(db: Session, admin: AdminUser) -> str | None:
    return get_performance_scope(admin, db).own_profile_id


@router.get("/mine", dependencies=[my_access, take])
def my_surveys(admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    pid = _my_profile(db, admin)
    if pid is None:
        return {"items": [], "waiting": 0}
    items = []
    for inv in db.query(SurveyInvite).filter_by(profile_id=pid):
        s = db.get(Survey, inv.survey_id)
        if s is None or s.status == "draft":
            continue
        state = sv.effective_status(s)
        if state == "closed" and inv.status == "pending":
            continue  # a survey you didn't do and that has closed is no longer your business
        items.append({"id": s.id, "title": s.title, "topic": s.topic, "closes_on": s.closes_on.isoformat() if s.closes_on else None, "anonymous": s.anonymous,
                      "status": state, "mine": inv.status, "questions": len(sv.answerable(s.questions or []))})
    items.sort(key=lambda i: (i["mine"] != "pending", i["closes_on"] or "9999"))
    return {"items": items, "waiting": sum(1 for i in items if i["mine"] == "pending" and i["status"] == "open")}


@router.get("/mine/count", dependencies=[my_access, take])
def my_waiting_count(admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, int]:
    """Just the number of surveys waiting for me, for the sidebar badge."""
    return {"waiting": my_surveys(admin, db)["waiting"]}


def _mine(db: Session, admin: AdminUser, sid: str) -> tuple[Survey, SurveyInvite]:
    pid = _my_profile(db, admin)
    s = db.get(Survey, sid)
    inv = db.query(SurveyInvite).filter_by(survey_id=sid, profile_id=pid).first() if pid and s else None
    if s is None or inv is None or s.status == "draft":
        raise _NOT_FOUND  # not invited looks the same as not existing
    return s, inv


@router.get("/mine/{survey_id}", dependencies=[my_access, take])
def my_survey(survey_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    s, inv = _mine(db, admin, survey_id)
    if inv.status == "submitted":
        raise HTTPException(status_code=409, detail="You have already answered this survey. Thank you.")
    if sv.effective_status(s) != "open":
        raise HTTPException(status_code=409, detail="This survey has closed.")
    note = ("Your answers are anonymous. They are not linked to your name, and results are only shown once at least %d people have answered." % s.min_group
            if s.anonymous else "Your name is recorded with your answers.")
    return {"id": s.id, "title": s.title, "topic": s.topic, "description": s.description, "anonymous": s.anonymous, "privacy_note": note,
            "closes_on": s.closes_on.isoformat() if s.closes_on else None, "survey_questions": s.questions or []}


@router.post("/mine/{survey_id}/submit", dependencies=[my_access, take])
def submit_survey(survey_id: str, body: SubmitBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    s, inv = _mine(db, admin, survey_id)
    if sv.effective_status(s) != "open":
        raise HTTPException(status_code=409, detail="This survey has closed.")
    try:
        sv.submit(db, s, inv.profile_id, body.answers)
    except sv.SurveyError as exc:
        raise HTTPException(status_code=409 if "already" in str(exc) else 422, detail=str(exc)) from exc
    log_audit(db, admin.username, "survey.answered", "survey", s.id)  # that a person answered, never what they said
    return {"message": "Thank you. Your answers have been sent."}


# ---- HR / admin ----------------------------------------------------------------------------------------------------


# ---- campaigns (declared before "/{survey_id}" so the word "campaigns" is never read as a survey id) ------------------------------


class CampaignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", max_length=120)
    summary: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=4000)
    theme: str = "ember"
    pinned: bool = False
    notify: bool = True
    starts_on: date | None = None
    ends_on: date | None = None
    audience: dict[str, Any] | None = None
    survey_id: str | None = Field(default=None, max_length=36)
    link_label: str | None = Field(default=None, max_length=40)
    link_url: str | None = Field(default=None, max_length=300)


class CampaignStatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: Literal["published", "draft"]


def _campaign_json(db: Session, c: SurveyCampaign, staff: bool = False) -> dict[str, Any]:
    survey = db.get(Survey, c.survey_id) if c.survey_id else None
    return {"id": c.id, "title": c.title, "summary": c.summary, "body": c.body, "theme": c.theme, "pinned": c.pinned, "notify": c.notify,
            "status": camp.state(c), "stored_status": c.status, "starts_on": c.starts_on.isoformat() if c.starts_on else None,
            "ends_on": c.ends_on.isoformat() if c.ends_on else None, "audience": c.audience or {"all": True}, "survey_id": c.survey_id,
            "survey_title": survey.title if survey else None, "link_label": c.link_label, "link_url": c.link_url,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None, **cmedia.attach(db, c, staff=staff)}


def _campaign(db: Session, cid: str) -> SurveyCampaign:
    c = db.get(SurveyCampaign, cid)
    if c is None:
        raise HTTPException(status_code=404, detail="That campaign wasn't found.")
    return c


@router.get("/campaigns/mine", dependencies=[my_access, take])
def my_campaigns(admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Campaigns that are live right now and meant for me. Pinned first, then the newest."""
    pid = _my_profile(db, admin)
    cache: dict[str, set[str]] = {}
    def shown(c: SurveyCampaign) -> bool:
        s = camp.state(c)
        return s == "live" or (s == "ended" and cmedia.in_winners_window(c) and cmedia.has_winners(db, c.id, staff=True))  # winners stay up for a while after the end date

    rows = [c for c in db.query(SurveyCampaign).filter_by(status="published").all() if shown(c) and camp.sees(db, c, pid, cache)]
    rows.sort(key=lambda c: (not c.pinned, -(c.published_at or c.created_at).timestamp()))
    return {"items": [{**_campaign_json(db, c, staff=True), "my_survey": camp.survey_state(db, c, pid)} for c in rows]}


@router.get("/campaigns", dependencies=[manage])
def list_campaigns(db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = db.query(SurveyCampaign).order_by(SurveyCampaign.created_at.desc()).all()
    return {"items": [_campaign_json(db, c) for c in rows]}


@router.post("/campaigns", dependencies=[manage], status_code=201)
def create_campaign(body: CampaignBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        fields = camp.clean(db, body.model_dump())
    except camp.CampaignError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    c = SurveyCampaign(**fields, created_by_username=admin.username)
    db.add(c)
    db.commit()
    log_audit(db, admin.username, "campaign.created", "survey_campaign", c.id)
    return _campaign_json(db, c)


@router.get("/campaigns/{campaign_id}", dependencies=[manage])
def get_campaign(campaign_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return _campaign_json(db, _campaign(db, campaign_id))


@router.put("/campaigns/{campaign_id}", dependencies=[manage])
def update_campaign(campaign_id: str, body: CampaignBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    c = _campaign(db, campaign_id)
    try:
        fields = camp.clean(db, body.model_dump())
    except camp.CampaignError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    for k, v in fields.items():
        setattr(c, k, v)
    if c.status == "published":
        try:
            camp.ready_to_publish(c, cmedia.has_media(db, c.id))
        except camp.CampaignError as exc:
            db.rollback()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    log_audit(db, admin.username, "campaign.updated", "survey_campaign", c.id)
    return _campaign_json(db, c)


@router.post("/campaigns/{campaign_id}/status", dependencies=[manage])
def set_campaign_status(campaign_id: str, body: CampaignStatusBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Publish (it appears on the staff Campaigns page between its dates) or take it back to a draft. The bell notification goes out once, the first time it is live."""
    c = _campaign(db, campaign_id)
    notified = 0
    if body.to == "published":
        try:
            camp.ready_to_publish(c, cmedia.has_media(db, c.id))
        except camp.CampaignError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        c.status = "published"
        c.published_at = c.published_at or datetime.now(timezone.utc)
        if c.notify and not c.notified and camp.state(c) == "live":
            people, _ = sv.resolve_audience(db, c.audience or {"all": True})
            for p in people:
                notify(db, recipient_admin_id=p.admin_user_id, message=f'New campaign: "{c.title}". Open Surveys, then Campaigns, to read it.', link_path=MY_PAGE + "?tab=campaigns")
                notified += 1
            c.notified = True
    else:
        c.status = "draft"
    db.commit()
    log_audit(db, admin.username, "campaign.published" if body.to == "published" else "campaign.unpublished", "survey_campaign", c.id, {"notified": notified})
    return {**_campaign_json(db, c), "notified": notified}


@router.delete("/campaigns/{campaign_id}", dependencies=[manage])
def delete_campaign(campaign_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    c = _campaign(db, campaign_id)
    cmedia.remove_all(db, c.id)  # the stored pictures and videos go too
    db.delete(c)
    db.commit()
    log_audit(db, admin.username, "campaign.deleted", "survey_campaign", campaign_id)
    return {"message": "Campaign deleted."}


router.include_router(_campaign_media_router)  # pictures, videos, winners, poster ideas


class FromTemplateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_id: str = Field(min_length=1, max_length=60)
    title: str = Field(min_length=3, max_length=150)


class SaveTemplateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=300)


def _row_dict(row: SurveyTemplate, builtin: bool) -> dict[str, Any]:
    return {"id": row.id, "name": row.name, "description": row.description, "topic": row.topic, "intro": row.intro, "questions": row.questions or [], "builtin": builtin, "edited": builtin}


def _template(db: Session, tid: str) -> dict[str, Any]:
    """A built-in template, or the saved edit of it (a row with the same id), or one of HR's own templates."""
    row = db.get(SurveyTemplate, tid)
    builtin = next((t for t in survey_templates.BUILTIN if t["id"] == tid), None)
    if row is not None:
        return _row_dict(row, builtin is not None)
    if builtin is not None:
        return {**builtin, "builtin": True, "edited": False}
    raise HTTPException(status_code=404, detail="That template wasn't found.")


def _info(t: dict[str, Any]) -> dict[str, Any]:
    return {"id": t["id"], "name": t["name"], "description": t["description"], "topic": t["topic"], "questions": len(sv.answerable(t["questions"])), "builtin": t["builtin"], "edited": t.get("edited", False)}


class TemplateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=300)
    topic: str | None = Field(default=None, max_length=120)
    intro: str | None = Field(default=None, max_length=3000)
    questions: list[dict[str, Any]] = Field(default_factory=list, max_length=sv.MAX_QUESTIONS)


@router.get("/templates", dependencies=[manage])
def list_templates(db: Session = Depends(get_db)) -> dict[str, Any]:
    items = [_info(_template(db, t["id"])) for t in survey_templates.BUILTIN]
    mine = db.query(SurveyTemplate).filter(~SurveyTemplate.id.like("builtin:%")).order_by(SurveyTemplate.created_at.desc()).all()
    items += [_info(_row_dict(t, False)) for t in mine]
    return {"items": items}


@router.get("/templates/{template_id}", dependencies=[manage])
def get_template(template_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    t = _template(db, template_id)
    try:
        qs = survey_templates.fill(db, t["questions"])  # the branch list shows as real branch names so it can be edited like any other drop-down
    except sv.SurveyError as exc:
        raise _bad(exc) from exc
    return {**_info(t), "intro": t.get("intro"), "template_questions": qs}


@router.put("/templates/{template_id}", dependencies=[manage])
def update_template(template_id: str, body: TemplateBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Edits a template. For a built-in one this saves your version next to it (the original stays in the code and can be restored)."""
    _template(db, template_id)  # 404 if unknown
    try:
        questions = sv.validate_questions(body.questions)
    except sv.SurveyError as exc:
        raise _bad(exc) from exc
    if not sv.answerable(questions):
        raise HTTPException(status_code=422, detail="A template needs at least one question.")
    row = db.get(SurveyTemplate, template_id)
    if row is None:
        row = SurveyTemplate(id=template_id, created_by_username=admin.username)
        db.add(row)
    row.name, row.description, row.topic, row.intro, row.questions = " ".join(body.name.split()), (body.description or "").strip() or None, (body.topic or "").strip() or None, (body.intro or "").strip() or None, questions
    db.commit()
    log_audit(db, admin.username, "survey.template_edited", "survey_template", template_id)
    return get_template(template_id, db)


@router.post("/from-template", dependencies=[manage], status_code=201)
def from_template(body: FromTemplateBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    t = _template(db, body.template_id)
    try:
        questions = survey_templates.fill(db, t["questions"])
    except sv.SurveyError as exc:
        raise _bad(exc) from exc
    s = Survey(title=" ".join(body.title.split()), topic=t.get("topic"), description=t.get("intro"), anonymous=True, min_group=5, audience={}, questions=questions, created_by_username=admin.username)
    db.add(s)
    db.commit()
    log_audit(db, admin.username, "survey.created", "survey", s.id, {"template": t["id"]})
    return _full(db, s)


@router.delete("/templates/{template_id}", dependencies=[manage])
def delete_template(template_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    """Deletes one of HR's own templates. For a built-in one it removes your edits and puts the original back."""
    row = db.get(SurveyTemplate, template_id)
    if row is None:
        raise HTTPException(status_code=404, detail="That template wasn't found, or it is a built-in one you haven't changed.")
    builtin = any(t["id"] == template_id for t in survey_templates.BUILTIN)
    db.delete(row)
    db.commit()
    log_audit(db, admin.username, "survey.template_reset" if builtin else "survey.template_deleted", "survey_template", template_id)
    return {"message": "Original restored." if builtin else "Template deleted."}


@router.post("/audience-preview", dependencies=[manage])
def audience_preview(body: AudienceBody, db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        a = sv.validate_audience(body.audience)
    except sv.SurveyError as exc:
        raise _bad(exc) from exc
    people, no_login = sv.resolve_audience(db, a)
    return {"count": len(people), "without_login": no_login, "empty": sv.audience_is_empty(a),
            "sample": [p.full_name for p in sorted(people, key=lambda p: p.full_name)[:12]]}


@router.post("", dependencies=[manage], status_code=201)
def create_survey(body: SurveyBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    s = Survey(**_clean(body), created_by_username=admin.username)
    db.add(s)
    db.commit()
    log_audit(db, admin.username, "survey.created", "survey", s.id)
    return _full(db, s)


@router.get("", dependencies=[manage])
def list_surveys(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"items": [_summary(db, s) for s in db.query(Survey).order_by(Survey.created_at.desc())]}


@router.get("/{survey_id}", dependencies=[manage])
def get_survey(survey_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return _full(db, _get(db, survey_id))


@router.put("/{survey_id}", dependencies=[manage])
def update_survey(survey_id: str, body: SurveyBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _get(db, survey_id)
    new = _clean(body)
    if sv.response_count(db, s) > 0:
        # Once people have answered, the questions, the anonymity setting and the minimum group are fixed so earlier answers keep their meaning.
        if new["questions"] != (s.questions or []) or new["anonymous"] != s.anonymous or new["min_group"] != s.min_group:
            raise HTTPException(status_code=409, detail="People have already answered, so the questions can't change. Duplicate the survey to make a new version.")
    for k, v in new.items():
        setattr(s, k, v)
    db.commit()
    log_audit(db, admin.username, "survey.updated", "survey", s.id)
    return _full(db, s)


@router.post("/{survey_id}/duplicate", dependencies=[manage], status_code=201)
def duplicate(survey_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _get(db, survey_id)
    c = Survey(title=(s.title + " (copy)")[:150], topic=s.topic, description=s.description, anonymous=s.anonymous, min_group=s.min_group, closes_on=None,
               audience=dict(s.audience or {}), questions=list(s.questions or []), created_by_username=admin.username)
    db.add(c)
    db.commit()
    log_audit(db, admin.username, "survey.created", "survey", c.id, {"copied_from": s.id})
    return _full(db, c)


@router.delete("/{survey_id}", dependencies=[manage])
def delete_survey(survey_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    s = _get(db, survey_id)
    db.query(SurveyResponse).filter_by(survey_id=s.id).delete()
    db.query(SurveyInvite).filter_by(survey_id=s.id).delete()
    db.delete(s)
    db.commit()
    log_audit(db, admin.username, "survey.deleted", "survey", survey_id)
    return {"message": "Survey deleted."}


def _tell(db: Session, s: Survey, people: list[StaffProfile]) -> None:
    for p in people:
        if p.admin_user_id:
            notify(db, recipient_admin_id=p.admin_user_id, message=f'A new survey is waiting for you: "{s.title}". It takes a few minutes.', link_path=MY_PAGE)


@router.post("/{survey_id}/status", dependencies=[manage])
def set_status(survey_id: str, body: StatusBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _get(db, survey_id)
    if body.to == "open":
        if not sv.answerable(s.questions or []):
            raise HTTPException(status_code=422, detail="Add at least one question before opening the survey.")
        if sv.audience_is_empty(s.audience or {}):
            raise HTTPException(status_code=422, detail="Choose who should answer before opening the survey.")
        if s.closes_on is not None and s.closes_on < date.today():
            raise HTTPException(status_code=422, detail="The closing date has already passed. Pick a later date first.")
        fresh = sv.add_invites(db, s)
        if not fresh and db.query(SurveyInvite).filter_by(survey_id=s.id).count() == 0:
            raise HTTPException(status_code=422, detail="Nobody who can sign in matches that audience yet.")
        first_time = s.status == "draft"
        s.status = "open"
        if first_time:
            s.opened_at = sv.datetime.now(sv.timezone.utc)
        _tell(db, s, fresh)
    else:
        if s.status != "open":
            raise HTTPException(status_code=409, detail="Only an open survey can be closed.")
        s.status = "closed"
        s.closed_at = sv.datetime.now(sv.timezone.utc)
    db.commit()
    log_audit(db, admin.username, f"survey.{s.status}", "survey", s.id)
    return _full(db, s)


@router.post("/{survey_id}/sync", dependencies=[manage])
def sync(survey_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _get(db, survey_id)
    if s.status == "draft":
        raise HTTPException(status_code=409, detail="Open the survey first.")
    fresh = sv.add_invites(db, s)
    if sv.effective_status(s) == "open":
        _tell(db, s, fresh)
    db.commit()
    log_audit(db, admin.username, "survey.audience_synced", "survey", s.id, {"added": len(fresh)})
    return {"added": len(fresh), **sv.progress(db, s)}


@router.get("/{survey_id}/participation", dependencies=[manage])
def participation(survey_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _get(db, survey_id)
    names = {i: n for i, n in db.query(StaffProfile.id, StaffProfile.full_name)}
    rows = sorted(({"name": names.get(i.profile_id, "Unknown"), "done": i.status == "submitted"} for i in db.query(SurveyInvite).filter_by(survey_id=s.id)), key=lambda r: (r["done"], r["name"]))
    last = db.query(SurveyReminder).filter_by(survey_id=s.id).order_by(SurveyReminder.sent_at.desc()).first()
    return {"items": rows, **sv.progress(db, s), "last_reminded_at": last.sent_at.isoformat() if last else None, "can_remind": sv.effective_status(s) == "open" and _can_remind(last),
            "email_configured": performance_channels.email_configured()}


@router.get("/{survey_id}/results", dependencies=[manage])
def get_results(survey_id: str, breakdown_by: str | None = None, db: Session = Depends(get_db)) -> dict[str, Any]:
    s = _get(db, survey_id)
    try:
        return sv.results(db, s, breakdown_by)
    except sv.SurveyError as exc:
        raise _bad(exc) from exc


@router.get("/{survey_id}/results.csv", dependencies=[manage])
def results_csv(survey_id: str, breakdown_by: str | None = None, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> Response:
    s = _get(db, survey_id)
    try:
        body = sv.results_csv(db, s, breakdown_by)
    except sv.SurveyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log_audit(db, admin.username, "survey.exported", "survey", s.id)
    name = "".join(c if c.isalnum() else "-" for c in s.title).strip("-").lower()[:50] or "survey"
    return Response(content=body, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}-results.csv"'})


REMIND_EVERY = timedelta(hours=20)


def _can_remind(last: SurveyReminder | None) -> bool:
    if last is None:
        return True
    at = last.sent_at if last.sent_at.tzinfo else last.sent_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - at >= REMIND_EVERY


@router.post("/{survey_id}/remind", dependencies=[manage])
def remind(survey_id: str, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Nudges only the people who haven't answered: a bell notification, plus email for those who have an address and email turned on.
    The wording is the same for everyone and names nobody. Limited to once a day per survey so nobody is nagged."""
    s = _get(db, survey_id)
    if sv.effective_status(s) != "open":
        raise HTTPException(status_code=409, detail="Only an open survey can be reminded about.")
    last = db.query(SurveyReminder).filter_by(survey_id=s.id).order_by(SurveyReminder.sent_at.desc()).first()
    if not _can_remind(last):
        raise HTTPException(status_code=409, detail="A reminder already went out in the last day. You can send another tomorrow.")
    pending = [pid for (pid,) in db.query(SurveyInvite.profile_id).filter_by(survey_id=s.id, status="pending")]
    if not pending:
        raise HTTPException(status_code=409, detail="Everyone has already answered.")
    when = f" by {s.closes_on.strftime('%d %b %Y')}" if s.closes_on else ""
    msg = f'Reminder: the survey "{s.title}" is still waiting for you{when}. It takes a few minutes.'
    day = date.today()
    kind = "sv" + s.id[:8]
    bell = emailed = 0
    for pid, admin_id in db.query(StaffProfile.id, StaffProfile.admin_user_id).filter(StaffProfile.id.in_(pending)):
        user = db.get(AdminUser, admin_id) if admin_id else None
        if user is None or not getattr(user, "is_active", True):
            continue
        notify(db, recipient_admin_id=user.id, message=msg, link_path=MY_PAGE)
        bell += 1
        try:
            out = performance_channels.deliver(db, user, kind=kind, day=day, subject=f"Reminder: {s.title}",
                                               email_body=f'Hello,\n\n{msg}\n\nSign in to the Bidii admin portal and open "Surveys" in the menu.\n', sms_text=msg)
            emailed += 1 if out.get("email") == "sent" else 0
        except Exception:  # noqa: BLE001 - a failed email must never stop the in-app reminder
            db.rollback()
    db.add(SurveyReminder(survey_id=s.id, recipients=bell, sent_by_username=admin.username))
    db.commit()
    log_audit(db, admin.username, "survey.reminded", "survey", s.id, {"people": bell, "emailed": emailed})
    return {"reminded": bell, "emailed": emailed, "email_configured": performance_channels.email_configured()}


@router.post("/{survey_id}/save-template", dependencies=[manage], status_code=201)
def save_template(survey_id: str, body: SaveTemplateBody, admin: AdminUser = Depends(get_current_admin), db: Session = Depends(get_db)) -> dict[str, str]:
    s = _get(db, survey_id)
    if not sv.answerable(s.questions or []):
        raise HTTPException(status_code=422, detail="Add some questions before saving a template.")
    t = SurveyTemplate(name=" ".join(body.name.split()), description=(body.description or "").strip() or None, topic=s.topic, intro=s.description,
                       questions=list(s.questions or []), created_by_username=admin.username)
    db.add(t)
    db.commit()
    log_audit(db, admin.username, "survey.template_saved", "survey_template", t.id)
    return {"id": t.id, "message": "Template saved."}
