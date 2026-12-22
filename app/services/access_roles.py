"""
The list of dashboard ("access") roles: the built-in ones (defined in code, unchanged) plus any custom ones an administrator
created on the Roles & Permissions page (stored in `access_roles`).

Everything that used to ask "is this a valid role?" against a fixed list now asks `is_known_role(db, role)`, and everything
that listed the configurable roles now asks `configurable_roles(db)`. With no custom roles the answers are identical to the
old fixed lists, so behaviour is unchanged until an administrator creates a role.

Not to be confused with performance JOB roles (`performance_roles`), which decide how someone is measured. The two stay
separate; a job role may name a "default access role" so a new login for that job starts with sensible access.
"""

from __future__ import annotations

import re

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.access_role import AccessRole
from app.models.admin_user import AdminUser
from app.models.loan_application import LoanApplication
from app.services.role_permissions import ALL_ROLES, CONFIGURABLE_ROLES, PERFORMANCE_ROLE

BUILTIN_LABELS: dict[str, str] = {
    "admin": "Admin",
    "loan_officer": "Loan Officer",
    "hr": "HR",
    "marketing_manager": "Marketing Manager",
    "branch_office_admin": "Branch Office Admin",
    "check_off_agent": "Check Off Agent",
    "logbook_agent": "Logbook Agent",
    "rental_loan_agent": "Rental Loan Agent",
    "sme_loan_agent": "SME Loan Agent",
    "mobile_loan_agent": "Mobile Loan Agent",
    "staff": "Staff (own performance only)",
}

# Never usable as the key of a custom role: built-ins, the performance "line manager" column, and words the API uses as paths.
RESERVED_KEYS: frozenset[str] = frozenset({*BUILTIN_LABELS, "line_manager", "mine", "roles", "new", "all", "none"})

KEY_MAX_LEN = 20
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,19}$")
LOAN_VIEWS = ("none", "own", "own_branch", "all")  # "own" = only applications assigned to that person


class RoleKeyError(ValueError):
    """The requested key is malformed, reserved or already taken."""


def slugify_key(label: str) -> str:
    """'Customer Service' -> 'customer_service' (at most 20 characters, starts with a letter)."""
    slug = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"r_{slug}".strip("_")
    return slug[:KEY_MAX_LEN].rstrip("_")


def validate_key(db: Session, key: str) -> str:
    if not KEY_PATTERN.match(key):
        raise RoleKeyError("The role key must be 3-20 characters: lowercase letters, numbers and underscores, starting with a letter.")
    if key in RESERVED_KEYS:
        raise RoleKeyError(f'"{key}" is reserved for a built-in role. Choose another name.')
    if db.query(AccessRole.id).filter(AccessRole.key == key).first() is not None:
        raise RoleKeyError(f'A role with the key "{key}" already exists.')
    return key


def unique_key_for(db: Session, label: str) -> str:
    """A free key made from the label ('customer_service', then 'customer_service2', ...)."""
    base = slugify_key(label)
    if len(base) < 3:
        base = (base + "_role")[:KEY_MAX_LEN]
    candidate, n = base, 1
    while candidate in RESERVED_KEYS or db.query(AccessRole.id).filter(AccessRole.key == candidate).first() is not None:
        n += 1
        suffix = str(n)
        candidate = f"{base[: KEY_MAX_LEN - len(suffix)]}{suffix}"
    return candidate


def custom_roles(db: Session) -> list[AccessRole]:
    return db.query(AccessRole).filter(AccessRole.is_active.is_(True)).order_by(AccessRole.label.asc()).all()


def get_custom_role(db: Session, key: str) -> AccessRole | None:
    return db.query(AccessRole).filter(AccessRole.key == key, AccessRole.is_active.is_(True)).first()


def configurable_roles(db: Session) -> list[str]:
    """Every role whose menus/permissions can be edited: the built-ins (except admin) then the custom ones."""
    return [*CONFIGURABLE_ROLES, *(r.key for r in custom_roles(db))]


def is_known_role(db: Session, role: str) -> bool:
    return role in ALL_ROLES or get_custom_role(db, role) is not None


def is_custom_role(db: Session, role: str) -> bool:
    return role not in ALL_ROLES and get_custom_role(db, role) is not None


def role_label(db: Session, role: str) -> str:
    if role in BUILTIN_LABELS:
        return BUILTIN_LABELS[role]
    row = get_custom_role(db, role)
    return row.label if row is not None else role


def loan_view_for(db: Session, role: str) -> str:
    """'none' for every built-in role (they have their own rules) and for unknown roles; the saved choice for a custom role.
    The "Staff (own performance only)" login never sees the organisation's loans: it gets "own", only the applications assigned to that person."""
    if role == PERFORMANCE_ROLE:
        return "own"
    if role in ALL_ROLES:
        return "none"
    row = get_custom_role(db, role)
    return row.loan_view if row is not None and row.loan_view in LOAN_VIEWS else "none"


def user_counts(db: Session) -> dict[str, int]:
    rows = db.query(AdminUser.role, func.count(AdminUser.id)).group_by(AdminUser.role).all()
    return {role: count for role, count in rows}


def role_catalog(db: Session) -> list[dict]:
    """Every selectable role for dropdowns: built-ins in their usual order, then custom roles A-Z."""
    items: list[dict] = [
        {"key": key, "label": BUILTIN_LABELS[key], "is_custom": False, "description": None, "loan_view": None}
        for key in ALL_ROLES
    ]
    items.extend(
        {"key": r.key, "label": r.label, "is_custom": True, "description": r.description, "loan_view": r.loan_view}
        for r in custom_roles(db)
    )
    return items


def apply_custom_loan_view(db: Session, query, admin: AdminUser):
    """
    Narrows a LoanApplication query for a CUSTOM role by its saved "loan view": "all" keeps every application, "own_branch"
    keeps only its login's branch, "none" (the default) keeps nothing. Built-in roles are never passed through here - they keep
    their own long-standing rules. View only: editing, assigning and notes stay limited to the built-in loan roles.
    """
    view = loan_view_for(db, admin.role)
    if view == "all":
        return query
    if view == "own":
        return query.filter(LoanApplication.assigned_loan_officer_id == admin.id)
    if view == "own_branch" and admin.branch_id:
        return query.filter(LoanApplication.assigned_branch_id == admin.branch_id)
    return query.filter(False)  # noqa: E712 - nothing, not everything


# ---------------------------------------------------------------------------
# Abilities: extra things a CUSTOM role may do, ticked when the role is created or edited on Roles & Permissions.
# The built-in roles keep their own long-standing rules and are never affected; "admin" can always do everything.
# To offer a new ability later: add one entry here, then check it where the action happens (has_ability / require_ability).
# ---------------------------------------------------------------------------

ABILITIES: tuple[dict, ...] = (
    {
        "key": "loans.manage",
        "label": "Work on loan applications",
        "description": "Change status, move an application to another branch, assign an officer or agent, add notes, and use every filter on the Loan Applications page. Needs the Loan Applications menu and a loan view of \"All\" (or \"Own branch\").",
        "group": "Loan applications",
        "sensitive": False,
    },
    {
        "key": "loans.delete",
        "label": "Delete loan applications",
        "description": "Permanently remove a loan application with its notes and tasks. Cannot be undone.",
        "group": "Loan applications",
        "sensitive": True,
    },
    {
        "key": "contacts.delete",
        "label": "Delete contact messages",
        "description": "Permanently remove a contact message and its reply task. Cannot be undone.",
        "group": "Contact messages",
        "sensitive": True,
    },
)
ABILITY_KEYS: frozenset[str] = frozenset(a["key"] for a in ABILITIES)


def abilities_for(db: Session, role: str) -> list[str]:
    """What a role may do beyond menus: every ability for admin, the saved ticks for a custom role, nothing for built-ins."""
    if role == "admin":
        return [a["key"] for a in ABILITIES]
    if role in ALL_ROLES:
        return []
    row = get_custom_role(db, role)
    if row is None or not row.is_active:
        return []
    return [k for k in (row.abilities or []) if k in ABILITY_KEYS]


def has_ability(db: Session, admin: AdminUser, key: str) -> bool:
    return key in abilities_for(db, admin.role)


def can_see_application(db: Session, admin: AdminUser, record: LoanApplication) -> bool:
    """For a custom role: is this application inside its loan view ('all', or its own branch)? Admin: always."""
    if admin.role == "admin":
        return True
    view = loan_view_for(db, admin.role)
    if view == "all":
        return True
    if view == "own":
        return record.assigned_loan_officer_id == admin.id
    if view == "own_branch" and admin.branch_id:
        return record.assigned_branch_id == admin.branch_id
    return False


def can_work_application(db: Session, admin: AdminUser, record: LoanApplication) -> bool:
    """A custom role with "Work on loan applications" may act on the applications it can see."""
    return admin.role not in ALL_ROLES and has_ability(db, admin, "loans.manage") and can_see_application(db, admin, record)


def require_ability(key: str, menu: str | None = None):
    """
    FastAPI dependency: lets admin through, and any custom role that has been given `key` (and, when `menu` is named,
    that also has that menu). Re-reads the database on every request, like require_menu_access, so a change on the
    Roles & Permissions page applies at once.
    """
    from fastapi import Depends, HTTPException, status

    from app.database import get_db
    from app.services.auth import get_current_admin
    from app.services.role_permissions import get_effective_menus_for_role

    def dependency(current_admin=Depends(get_current_admin), db: Session = Depends(get_db)):
        if current_admin.role == "admin":
            return current_admin
        if key in abilities_for(db, current_admin.role) and (menu is None or menu in get_effective_menus_for_role(db, current_admin.role)):
            return current_admin
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have permission to access this.")

    return dependency
