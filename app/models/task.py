"""
Tasks module: things people on the platform need to get done, with an owner, a due date and
progress - so staff can track what is assigned to them and an admin can see everything.

Statuses, priorities and areas are plain strings (validated in app/schemas/task.py), not
database enums, so adding one later never needs a database-level migration.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

TASK_STATUSES = ("todo", "in_progress", "blocked", "done", "cancelled")
OPEN_TASK_STATUSES = ("todo", "in_progress", "blocked")
TASK_PRIORITIES = ("low", "medium", "high", "urgent")
# The part of the platform a task is about - used to group and filter.
TASK_AREAS = ("general", "loans", "careers", "recruitment", "performance", "content", "operations")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    assigned_to_id: Mapped[str | None] = mapped_column(ForeignKey("admin_users.id"), nullable=True, index=True)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("admin_users.id"), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="todo", index=True)
    priority: Mapped[str] = mapped_column(String(10), default="medium")
    area: Mapped[str] = mapped_column(String(30), default="general")
    progress: Mapped[int] = mapped_column(Integer, default=0)  # 0-100
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Optional in-app page the task relates to, e.g. "/admin/loan-applications".
    related_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Set only on tasks the system created itself (see app/services/auto_tasks.py): what kind of
    # record it follows and that record's id. Lets the task close itself when the record moves on.
    source_type: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    source_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # The last day an overdue / due-today reminder was sent for it (so people are nudged, not spammed).
    last_reminded_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TaskUpdate(Base):
    """One entry in a task's activity log: a note and/or a status/progress change."""

    __tablename__ = "task_updates"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    author_id: Mapped[str | None] = mapped_column(ForeignKey("admin_users.id"), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    old_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    new_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    progress: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
