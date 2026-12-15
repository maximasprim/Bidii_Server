"""
Single source of truth (server-side) for the dashboard's menu registry and
each role's default access, plus resolving the *effective* permissions -
DB overrides (RolePermission rows) layered over the defaults.

This mirrors, and is meant to stay in sync with, the frontend's
src/lib/roleAccess.ts DEFAULT_MENU_ACCESS/MENU_REGISTRY - if you add a
new dashboard page, add it to both. The frontend still ships these same
defaults so the sidebar has something sensible to show before the
GET /api/admin/role-permissions/mine request resolves, and if that
request ever fails (offline, backend down) - it does NOT need them to
match byte-for-byte, but a mismatch just means the UI briefly shows a
slightly different menu set than what the backend will ultimately
enforce for page access, until the fetch completes.
"""

from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.services.auth import get_current_admin

# (path, label) - path must match the routes registered in the frontend's
# App.tsx and the `to` values in AdminLayout's `tabs` list.
MENU_REGISTRY: list[tuple[str, str]] = [
    ("/admin", "Overview"),
    ("/admin/contacts", "Contact Messages"),
    ("/admin/loan-applications", "Loan Applications"),
    ("/admin/career-applications", "Career Applications"),
    ("/admin/ats", "Candidate Screening"),
    ("/admin/news", "News Articles"),
    ("/admin/jobs", "Job Listings"),
    ("/admin/notifications", "Candidate Notifications"),
    ("/admin/loan-terms", "Products"),
    ("/admin/branches", "Branches"),
    ("/admin/users", "System Users"),
    ("/admin/role-permissions", "Roles & Permissions"),
    ("/admin/loan-routing", "Loan Routing"),
    ("/admin/tasks", "Tasks"),
    ("/admin/training", "Training & Orientation"),
    ("/admin/audit-trail", "Audit Trail"),
]
MENU_PATHS: set[str] = {path for path, _label in MENU_REGISTRY}

# "admin" is deliberately absent - it always has every menu, is never
# stored in the DB, and can't be edited via the settings endpoints below.
CONFIGURABLE_ROLES = [
    "loan_officer",
    "hr",
    "marketing_manager",
    "branch_office_admin",
    "check_off_agent",
    "logbook_agent",
    "rental_loan_agent",
    "sme_loan_agent",
    "mobile_loan_agent",
]
ALL_ROLES = ["admin", *CONFIGURABLE_ROLES]

# Same defaults as the frontend's DEFAULT_MENU_ACCESS in src/lib/roleAccess.ts.
DEFAULT_MENU_ACCESS: dict[str, list[str]] = {
    "loan_officer": ["/admin", "/admin/loan-applications", "/admin/loan-terms"],
    "hr": ["/admin", "/admin/career-applications", "/admin/ats", "/admin/jobs", "/admin/notifications"],
    "marketing_manager": ["/admin", "/admin/contacts", "/admin/news", "/admin/jobs"],
    "branch_office_admin": ["/admin", "/admin/loan-applications", "/admin/loan-terms"],
    "check_off_agent": ["/admin/loan-applications"],
    "logbook_agent": ["/admin/loan-applications"],
    "rental_loan_agent": ["/admin/loan-applications"],
    "sme_loan_agent": ["/admin/loan-applications"],
    "mobile_loan_agent": ["/admin/loan-applications"],
}


# --- Staff Performance module (feature-flagged) -------------------------------
# With PERFORMANCE_MODULE_ENABLED=false (the default) nothing below runs and the
# registry, roles and defaults above are exactly what they always were.
PERFORMANCE_MENU_REGISTRY: list[tuple[str, str]] = [
    ("/admin/my-performance", "My Performance"),
    ("/admin/performance", "Staff Performance"),
    ("/admin/performance-settings", "Performance Settings"),
]
# Generic access role for people who only need the performance module (e.g. a
# Credit Risk Analyst with no other dashboard duties).
PERFORMANCE_ROLE = "staff"
# Menus every role gets by default when the module is on. The settings menu is left out
# for everyone except HR (see PERFORMANCE_SETTINGS_ROLES): "admin" always has every menu.
# "/admin/performance" is shown to everyone because what a person can see inside
# it is decided by get_performance_scope from the database, not by this menu.
PERFORMANCE_DEFAULT_PATHS: list[str] = ["/admin/my-performance", "/admin/performance"]
# HR can view and edit the performance settings (job roles, KPIs, rating scales), so they get that menu too.
PERFORMANCE_SETTINGS_PATH = "/admin/performance-settings"
PERFORMANCE_SETTINGS_ROLES: tuple[str, ...] = ("hr",)

if get_settings().performance_module_enabled:
    MENU_REGISTRY.extend(PERFORMANCE_MENU_REGISTRY)
    MENU_PATHS.update(path for path, _label in PERFORMANCE_MENU_REGISTRY)
    CONFIGURABLE_ROLES.append(PERFORMANCE_ROLE)
    ALL_ROLES.append(PERFORMANCE_ROLE)
    for _role in list(DEFAULT_MENU_ACCESS):
        DEFAULT_MENU_ACCESS[_role] = [*DEFAULT_MENU_ACCESS[_role], *PERFORMANCE_DEFAULT_PATHS]
    DEFAULT_MENU_ACCESS[PERFORMANCE_ROLE] = list(PERFORMANCE_DEFAULT_PATHS)
    for _role in PERFORMANCE_SETTINGS_ROLES:
        DEFAULT_MENU_ACCESS[_role] = [*DEFAULT_MENU_ACCESS[_role], PERFORMANCE_SETTINGS_PATH]
    

# --- Tasks and Training & Orientation ---------------------------------------------------------------------------------
# On for every role by default (so nothing changes until an admin unticks a box on the Roles & Permissions page).
# Turning "Tasks" off only hides the page and blocks its API: tasks are still CREATED for that person automatically
# (see app/services/auto_tasks.py), they just can't open the list until the menu is switched back on.
TASKS_PATH = "/admin/tasks"
TRAINING_PATH = "/admin/training"
for _role in list(DEFAULT_MENU_ACCESS):
    DEFAULT_MENU_ACCESS[_role] = [*DEFAULT_MENU_ACCESS[_role], *[p for p in (TASKS_PATH, TRAINING_PATH) if p not in DEFAULT_MENU_ACCESS[_role]]]


def append_menus_once(db: Session, key: str, paths: list[str]) -> int:
    """
    Roles an admin has customised have a saved override that REPLACES the defaults, so a new menu added to the defaults
    never reaches them. This appends `paths` to every saved override, once (recorded under `key`), so nobody loses the
    page, and an admin who later unticks it is not overruled by the next restart. Returns the rows changed.
    """
    from app.models.app_migration import AppMigration
    from app.models.role_permission import RolePermission

    if db.get(AppMigration, key) is not None:
        return 0
    changed = 0
    for row in db.query(RolePermission).all():
        menus = list(row.allowed_menus or [])
        missing = [p for p in paths if p not in menus]
        if missing:
            row.allowed_menus = [*menus, *missing]
            row.updated_by = "system:new-menus"
            changed += 1
    db.add(AppMigration(key=key))
    db.commit()
    return changed


@dataclass
class RoleMenus:
    role: str
    allowed_menus: list[str]
    is_default: bool  # True if this is DEFAULT_MENU_ACCESS, not a saved DB override


def get_all_effective_permissions(db: Session) -> list[RoleMenus]:
    """Every configurable role's current effective permissions (DB override if one exists, else the default).

    Built-in roles first (unchanged), then any custom roles created on the Roles & Permissions page. A custom role
    has no built-in default: until menus are saved for it, it can open nothing.
    """
    from app.models.role_permission import RolePermission
    from app.services.access_roles import configurable_roles  # imported here: access_roles imports this module

    overrides = {row.role: row.allowed_menus for row in db.query(RolePermission).all()}
    return [
        RoleMenus(role=role, allowed_menus=overrides.get(role, DEFAULT_MENU_ACCESS.get(role, [])), is_default=role not in overrides)
        for role in configurable_roles(db)
    ]


def get_effective_menus_for_role(db: Session, role: str) -> list[str]:
    """
    What one admin actually sees in their own sidebar right now. "admin"
    always gets every menu, unconditionally - there's no DB row to check
    and no way to restrict it via this system, by design (prevents an
    admin from ever locking themselves, or every admin, out).
    """
    if role == "admin":
        return [path for path, _label in MENU_REGISTRY]

    from app.models.role_permission import RolePermission

    row = db.query(RolePermission).filter(RolePermission.role == role).first()
    if row is not None:
        return row.allowed_menus
    return DEFAULT_MENU_ACCESS.get(role, [])


def require_menu_access(menu_path: str):
    """
    FastAPI dependency factory - restricts a route to admins whose
    effective menu permissions (a DB override if one has been saved for
    their role, else DEFAULT_MENU_ACCESS above) include `menu_path`.

    Before this existed, menu permissions only controlled what the admin
    *sidebar* showed - every ATS endpoint accepted any authenticated
    admin regardless of role, so a role with "/admin/ats" hidden from
    its sidebar (e.g. loan_officer, marketing_manager) could still call
    the ATS API directly and read candidate screening data. This closes
    that gap using the exact same effective-permissions data the
    sidebar already resolves via GET /api/admin/role-permissions/mine -
    nothing new to keep in sync, no separate list to maintain.

    "admin" always passes, same as get_effective_menus_for_role. A role
    change (or a saved RolePermission override) takes effect on an
    admin's very next request, since this re-reads the DB every time
    rather than trusting anything cached in the JWT.
    """

    def dependency(current_admin=Depends(get_current_admin), db: Session = Depends(get_db)):
        if menu_path not in get_effective_menus_for_role(db, current_admin.role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your role doesn't have access to this section.",
            )
        return current_admin

    return dependency



def require_any_menu(*menu_paths: str):
    """
    Like require_menu_access, but passes when the role has AT LEAST ONE of `menu_paths`.

    For endpoints that more than one page legitimately uses - e.g. the job list feeds both Job Listings and Candidate
    Screening, and a candidate's record is opened from both Career Applications and Candidate Screening - so a role that can
    open any of those pages keeps working, while a role that can open none of them is refused. Same data source as the
    sidebar (the role's effective menus), re-read on every request.
    """

    def dependency(current_admin=Depends(get_current_admin), db: Session = Depends(get_db)):
        if current_admin.role != "admin" and not set(menu_paths) & set(get_effective_menus_for_role(db, current_admin.role)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your role doesn't have access to this section.",
            )
        return current_admin

    return dependency
