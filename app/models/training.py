"""
Training & orientation module: materials (files, videos, links) for staff, organised by category, with optional
"I have read and understood" acknowledgments tracked per person.

Categories, kinds and the like are plain strings validated in app/schemas/training.py (not database enums), so adding
a category later never needs a database migration. Uploaded files live in the private Supabase bucket under training/...
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

TRAINING_CATEGORIES = {
    "orientation": "Orientation & onboarding",
    "rules": "Rules & regulations",
    "policy": "HR policies & code of conduct",
    "training": "Training materials",
    "exit": "Exit procedures",
    "forms": "Forms & templates",
    "other": "Other",
}
TRAINING_KINDS = ("document", "video", "link")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TrainingMaterial(Base):
    __tablename__ = "training_materials"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(20), default="orientation", index=True)
    kind: Mapped[str] = mapped_column(String(10), default="document")  # document | video | link
    # An uploaded file (private storage path) ...
    file_path: Mapped[str | None] = mapped_column(String(300), nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # ... or a link (YouTube / Vimeo / Drive / a website).
    external_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    # Roles that should see it; empty = everyone. Admins and HR always see everything.
    audience_roles: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    requires_ack: Mapped[bool] = mapped_column(Boolean, default=False)
    # Goes up when the file is replaced or the content changes materially: everyone must acknowledge again.
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_published: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("admin_users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TrainingAcknowledgment(Base):
    """One person confirming they read/watched and understood one version of one material."""

    __tablename__ = "training_acknowledgments"
    __table_args__ = (UniqueConstraint("material_id", "admin_id", "version", name="uq_training_ack"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    material_id: Mapped[str] = mapped_column(ForeignKey("training_materials.id"), index=True)
    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_users.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
