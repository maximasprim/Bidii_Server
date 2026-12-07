"""
The Audit Trail page: a searchable, read-only history of what was done in the admin dashboard and by whom.

Reached through the dashboard menu "Audit Trail" (/admin/audit-trail). Administrators always have it; any other role only if an administrator
ticks it in Roles & Permissions. Nothing here can change or delete a line.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_audit_log import AdminAuditLog
from app.services.audit_trail import AREA_LABELS
from app.services.role_permissions import require_menu_access

router = APIRouter(
    prefix="/api/admin/audit-trail",
    tags=["admin-audit-trail"],
    dependencies=[Depends(require_menu_access("/admin/audit-trail"))],
)

NAIROBI = timezone(timedelta(hours=3))
EXPORT_LIMIT = 5000


def _filtered(
    db: Session, q: str | None, user: str | None, area: str | None, action: str | None, outcome: str | None,
    date_from: date | None, date_to: date | None,
):
    query = db.query(AdminAuditLog)
    if user:
        query = query.filter(AdminAuditLog.actor_username == user)
    if area:
        query = query.filter(AdminAuditLog.area == area)
    if action:
        query = query.filter(AdminAuditLog.action == action)
    if outcome:
        query = query.filter(AdminAuditLog.outcome == outcome)
    # Dates are Nairobi calendar days.
    if date_from:
        query = query.filter(AdminAuditLog.created_at >= datetime.combine(date_from, time.min, tzinfo=NAIROBI))
    if date_to:
        query = query.filter(AdminAuditLog.created_at < datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=NAIROBI))
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(or_(
            AdminAuditLog.summary.ilike(like), AdminAuditLog.actor_username.ilike(like), AdminAuditLog.entity_id.ilike(like),
            AdminAuditLog.path.ilike(like), AdminAuditLog.ip.ilike(like),
        ))
    return query.order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id)


def _row(r: AdminAuditLog) -> dict:
    created = r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)
    return {
        "id": r.id, "created_at": created.isoformat(), "actor_username": r.actor_username, "actor_role": r.actor_role, "action": r.action,
        "area": r.area, "area_label": AREA_LABELS.get(r.area, r.area.replace("-", " ").capitalize() if r.area else ""),
        "summary": r.summary, "entity_id": r.entity_id, "method": r.method, "path": r.path, "status_code": r.status_code,
        "outcome": r.outcome, "ip": r.ip, "user_agent": r.user_agent, "details": r.details,
    }


@router.get("")
def list_audit_trail(
    q: str | None = Query(None, max_length=100),
    user: str | None = Query(None, max_length=100),
    area: str | None = Query(None, max_length=60),
    action: str | None = Query(None, max_length=30),
    outcome: str | None = Query(None, pattern="^(ok|failed|denied)$"),
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    query = _filtered(db, q, user, area, action, outcome, date_from, date_to)
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return {"items": [_row(r) for r in rows], "total": total, "page": page, "page_size": page_size}


@router.get("/filters")
def audit_trail_filters(db: Session = Depends(get_db)) -> dict:
    """What can be picked in the page's drop-downs: the people and areas that actually appear in the trail."""
    users = [u for (u,) in db.query(AdminAuditLog.actor_username).filter(AdminAuditLog.actor_username != "").distinct().order_by(AdminAuditLog.actor_username)]
    areas = [a for (a,) in db.query(AdminAuditLog.area).filter(AdminAuditLog.area != "").distinct().order_by(AdminAuditLog.area)]
    actions = [a for (a,) in db.query(AdminAuditLog.action).distinct().order_by(AdminAuditLog.action)]
    return {"users": users, "areas": [{"value": a, "label": AREA_LABELS.get(a, a.replace("-", " ").capitalize())} for a in areas], "actions": actions}


def _safe_cell(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text  # stops a spreadsheet running a cell as a formula


@router.get("/export.csv")
def export_audit_trail(
    q: str | None = Query(None, max_length=100),
    user: str | None = Query(None, max_length=100),
    area: str | None = Query(None, max_length=60),
    action: str | None = Query(None, max_length=30),
    outcome: str | None = Query(None, pattern="^(ok|failed|denied)$"),
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
) -> Response:
    rows = _filtered(db, q, user, area, action, outcome, date_from, date_to).limit(EXPORT_LIMIT).all()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["When (Nairobi)", "Who", "Role", "Action", "Area", "What", "Record", "Result", "Address", "Details"])
    for r in rows:
        created = (r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)).astimezone(NAIROBI)
        writer.writerow([_safe_cell(x) for x in (created.strftime("%Y-%m-%d %H:%M:%S"), r.actor_username, r.actor_role, r.action, r.area,
                                                r.summary, r.entity_id, f"{r.outcome} ({r.status_code})", r.ip, r.details)])
    return Response(content=out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="audit-trail.csv"'})
