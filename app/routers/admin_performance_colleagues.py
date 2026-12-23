"""
Staff Performance - "My colleagues".  Prefix /api/admin/performance/colleagues

A read-only directory for every staff login: who they report to, who is in their team and who works in their branch or unit.
It carries NAMES AND JOB TITLES ONLY. No score, target, figure, appraisal, status, login, contact detail or note is ever returned here,
and the people shown are limited to the caller's own reporting line, team and unit - it is not a way to browse the organisation.
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.performance import PerformanceRole, PerformanceUnit, Region, StaffProfile, UnitRegionLink
from app.routers.admin_performance import my_access
from app.services.auth import get_current_admin
from app.services.performance_scope import get_performance_scope

router = APIRouter(prefix="/api/admin/performance/colleagues", tags=["admin-performance-colleagues"])

MAX_CHAIN = 12  # a reporting line is never this deep; the cap only guards against a loop in bad data
MAX_UNIT_PEOPLE = 200


class Person(BaseModel):
    name: str
    job_title: str
    relation: str  # manager | reports_to_me | peer | unit_manager | colleague


class ColleaguesResponse(BaseModel):
    has_profile: bool = False
    me_name: str | None = None
    me_job_title: str | None = None
    unit_name: str | None = None
    unit_kind: str | None = None
    region_name: str | None = None
    reporting_line: list[Person] = []  # my manager first, then theirs, upwards
    my_team: list[Person] = []  # people I manage, and people who share my manager
    my_unit: list[Person] = []  # everyone else who works in my unit
    unit_truncated: bool = False


def _active(q):
    return q.filter(StaffProfile.is_active.is_(True), StaffProfile.status != "exited")


@router.get("", response_model=ColleaguesResponse, dependencies=[my_access])
def my_colleagues(db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> ColleaguesResponse:
    scope = get_performance_scope(current_admin, db)
    me = db.get(StaffProfile, scope.own_profile_id) if scope.own_profile_id else None
    if me is None:
        return ColleaguesResponse()

    titles = {rid: name for rid, name in db.query(PerformanceRole.id, PerformanceRole.name)}
    title = lambda p: titles.get(p.performance_role_id, "")  # noqa: E731

    unit = db.get(PerformanceUnit, me.unit_id) if me.unit_id else None
    region_name = None
    if unit:
        today = date.today()
        link = (
            db.query(UnitRegionLink)
            .filter(UnitRegionLink.unit_id == unit.id, UnitRegionLink.effective_from <= today)
            .filter((UnitRegionLink.effective_to.is_(None)) | (UnitRegionLink.effective_to >= today))
            .order_by(UnitRegionLink.effective_from.desc())
            .first()
        )
        region = db.get(Region, link.region_id) if link else None
        region_name = region.name if region else None

    # Reporting line: manager, their manager, and so on upwards.
    line: list[Person] = []
    seen = {me.id}
    cur = db.get(StaffProfile, me.manager_id) if me.manager_id else None
    while cur is not None and cur.id not in seen and len(line) < MAX_CHAIN:
        seen.add(cur.id)
        if cur.is_active and cur.status != "exited":
            line.append(Person(name=cur.full_name, job_title=title(cur), relation="manager"))
        cur = db.get(StaffProfile, cur.manager_id) if cur.manager_id else None

    # Team: the people who report to me, and the people who share my manager.
    team: list[Person] = []
    taken = {me.id}
    for p in _active(db.query(StaffProfile).filter(StaffProfile.manager_id == me.id)).order_by(StaffProfile.full_name):
        team.append(Person(name=p.full_name, job_title=title(p), relation="reports_to_me"))
        taken.add(p.id)
    if me.manager_id:
        for p in _active(db.query(StaffProfile).filter(StaffProfile.manager_id == me.manager_id, StaffProfile.id != me.id)).order_by(StaffProfile.full_name):
            team.append(Person(name=p.full_name, job_title=title(p), relation="peer"))
            taken.add(p.id)

    # Unit: everyone else working in the same branch / team.
    people: list[Person] = []
    truncated = False
    if unit:
        rows = _active(db.query(StaffProfile).filter(StaffProfile.unit_id == unit.id, StaffProfile.id != me.id)).order_by(StaffProfile.full_name).limit(MAX_UNIT_PEOPLE + 1).all()
        truncated = len(rows) > MAX_UNIT_PEOPLE
        for p in rows[:MAX_UNIT_PEOPLE]:
            if p.id in taken:
                continue  # already shown under "my team"
            people.append(Person(name=p.full_name, job_title=title(p), relation="unit_manager" if unit.manager_profile_id == p.id else "colleague"))

    return ColleaguesResponse(
        has_profile=True,
        me_name=me.full_name,
        me_job_title=title(me),
        unit_name=unit.name if unit else None,
        unit_kind=unit.kind if unit else None,
        region_name=region_name,
        reporting_line=line,
        my_team=team,
        my_unit=people,
        unit_truncated=truncated,
    )
