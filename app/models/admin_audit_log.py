import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AdminAuditLog(Base):
    """
    One line of the dashboard's audit trail: who did what, to which record, when, from where, and whether it worked.
    Written by app/services/audit_trail.py; only ever added to (nothing in the app edits or deletes a line).
    Never holds passwords, tokens or request bodies.
    """

    __tablename__ = "admin_audit_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor_username: Mapped[str] = mapped_column(String(100), default="", index=True)  # kept as text so the trail survives a renamed or deleted login
    actor_role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    action: Mapped[str] = mapped_column(String(30), index=True)  # login, login_failed, login_blocked, password_reset, create, update, delete, action, download
    area: Mapped[str] = mapped_column(String(60), default="", index=True)  # the part of the dashboard, e.g. "users", "loan-applications"
    summary: Mapped[str] = mapped_column(String(400), default="")
    entity_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    method: Mapped[str | None] = mapped_column(String(8), nullable=True)
    path: Mapped[str | None] = mapped_column(String(300), nullable=True)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outcome: Mapped[str] = mapped_column(String(10), default="ok", index=True)  # ok | failed | denied
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(200), nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # e.g. {"role": ["hr", "admin"]} for a role change


Index("ix_admin_audit_log_area_created", AdminAuditLog.area, AdminAuditLog.created_at)
