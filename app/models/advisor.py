"""
AI Advisor - saved conversations and the short notes it keeps about each person.

Every table is NEW and nothing existing is altered. admin_id is a plain string (no foreign key), the same convention
the Staff Performance module uses, so the existing admin hard-delete flow can never hit a constraint from here.
Each row belongs to one login; no query in the advisor router ever reads another person's rows.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uuid() -> str:
    return str(uuid.uuid4())


class AdvisorConversation(Base):
    __tablename__ = "advisor_conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    admin_id: Mapped[str] = mapped_column(String(36), index=True)
    title: Mapped[str] = mapped_column(String(120), default="New chat")
    # PERSON_n codes used in this chat -> staff names, so the codes mean the same person for the whole conversation.
    aliases: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class AdvisorMessage(Base):
    __tablename__ = "advisor_messages"
    __table_args__ = (Index("ix_advisor_messages_conv_created", "conversation_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("advisor_conversations.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(10))  # user | assistant
    content: Mapped[str] = mapped_column(Text)  # what the person sees
    safe_content: Mapped[str | None] = mapped_column(Text, nullable=True)  # the same with staff names as PERSON_n codes: all the provider ever gets
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AdvisorMemory(Base):
    """A short note the advisor keeps about how to help this person (their preferences and working context)."""

    __tablename__ = "advisor_memories"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    admin_id: Mapped[str] = mapped_column(String(36), index=True)
    note: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
