import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AccessRole(Base):
    """
    A dashboard ("access") role created from the Roles & Permissions page, e.g. "Customer Service".

    Only CUSTOM roles are stored here. The built-in roles (admin, hr, loan_officer, ...) stay defined in code
    (app/services/role_permissions.py) exactly as before, so nothing about them can change by accident.

    A custom role's menus live in the existing `role_permissions` table (keyed by `key`), and its Staff Performance
    permissions in `performance_permission_grants` (also keyed by `key`) - this table only adds the name, the
    description and the few role-level settings (`loan_view`). That is what lets a new role be created without
    touching any code or any other role.

    This is NOT a performance job role (`performance_roles`): this decides what a login may open; a job role decides
    how the person is measured. The two are only linked by an optional "default access role" on the job role.
    """

    __tablename__ = "access_roles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Stored on admin_users.role (VARCHAR(20)), so a key is at most 20 characters.
    key: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    label: Mapped[str] = mapped_column(String(80))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What this role may see on the Loan Applications page and Overview (read-only; never edit):
    # "none" (default, same as any unrecognised role today) | "own_branch" (its login's branch) | "all".
    loan_view: Mapped[str] = mapped_column(String(20), default="none")
    # Extra things this role may DO beyond opening menus, e.g. ["loans.manage", "loans.delete"]. The list of possible
    # abilities lives in code (app/services/access_roles.py ABILITIES); an empty list changes nothing for anyone.
    abilities: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )
