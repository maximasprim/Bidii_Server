"""
The team view of the Tasks module: which logins count as "my team", and whether this person may look at / assign to them.

"My team" is the reporting line of the Staff Performance module, nothing else: the people who report to this person (directly or further down),
plus the people in any unit or region they manage - exactly the people the performance pages already show them. It is never the whole
organisation, even for a role that was ticked in the permission matrix (administrators see every task through the existing "All tasks" tab).

Two permissions control it (Roles & Permissions > Tasks), both off by default so nothing changes until someone ticks a box:
  tasks.view_team    see the team's tasks and workload (view only: changing someone else's task is still not allowed)
  tasks.assign_team  create a task and assign it to someone in the team

With the Staff Performance module switched off there are no reporting lines, so the whole feature is off.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.admin_user import AdminUser

# The Staff Performance code is imported inside the functions below, only once the module is known to be on: with it switched off
# nothing of it may be loaded (the app must be exactly the original app).
if TYPE_CHECKING:
    from app.services.performance_scope import PerformanceScope

VIEW_KEY = "tasks.view_team"
ASSIGN_KEY = "tasks.assign_team"


@dataclass(frozen=True)
class TeamAccess:
    can_view: bool = False
    can_assign: bool = False
    # Every login in the team (whether or not still active), never including the person themselves.
    member_ids: frozenset[str] = frozenset()
    # The active ones, for pickers and the workload table: {"user_id", "username", "full_name"}.
    members: list[dict] = field(default_factory=list)


NO_ACCESS = TeamAccess()


def _holds(db: Session, admin: AdminUser, key: str, scope: "PerformanceScope") -> bool:
    from app.services import performance_permissions as perm

    if admin.role == perm.ADMIN or perm.has_capability(db, admin.role, key):
        return True
    return key in perm.line_manager_keys(db) and perm.is_line_manager(scope)


def _team_profile_ids(db: Session, scope: "PerformanceScope") -> set[str]:
    from app.models.performance import StaffProfile
    from app.services.performance_scope import _reports_closure

    if scope.visible_ids is not None:
        return set(scope.visible_ids) - ({scope.own_profile_id} if scope.own_profile_id else set())
    # Administrators / HR / executives can see the whole organisation in Staff Performance; their TEAM is still just their own reporting line.
    if scope.own_profile_id is None:
        return set()
    rows = db.query(StaffProfile.id, StaffProfile.manager_id, StaffProfile.unit_id).all()
    return _reports_closure(scope.own_profile_id, rows)


def team_access(db: Session, admin: AdminUser) -> TeamAccess:
    if not get_settings().performance_module_enabled:
        return NO_ACCESS

    from app.models.performance import StaffProfile
    from app.services import performance_permissions as perm
    from app.services.performance_scope import get_performance_scope

    # Fast exit for the common case (an ordinary member of staff): no permission of this kind anywhere in sight, so no org-chart queries.
    if admin.role != perm.ADMIN:
        line_manager_on = perm.line_manager_keys(db) & {VIEW_KEY, ASSIGN_KEY}
        if not (perm.has_capability(db, admin.role, VIEW_KEY) or perm.has_capability(db, admin.role, ASSIGN_KEY) or line_manager_on):
            return NO_ACCESS

    scope = get_performance_scope(admin, db)
    can_view = _holds(db, admin, VIEW_KEY, scope)
    can_assign = _holds(db, admin, ASSIGN_KEY, scope)
    if not (can_view or can_assign):
        return NO_ACCESS

    profile_ids = _team_profile_ids(db, scope)
    if not profile_ids:
        return TeamAccess(can_view=can_view, can_assign=can_assign)

    rows = (
        db.query(StaffProfile.admin_user_id, StaffProfile.full_name)
        .filter(StaffProfile.id.in_(profile_ids), StaffProfile.admin_user_id.is_not(None))
        .all()
    )
    names = {uid: full for uid, full in rows if uid and uid != admin.id}
    if not names:
        return TeamAccess(can_view=can_view, can_assign=can_assign)

    users = db.query(AdminUser).filter(AdminUser.id.in_(names)).order_by(AdminUser.username.asc()).all()
    return TeamAccess(
        can_view=can_view,
        can_assign=can_assign,
        member_ids=frozenset(names),
        members=[{"user_id": u.id, "username": u.username, "full_name": names[u.id]} for u in users if u.is_active],
    )
