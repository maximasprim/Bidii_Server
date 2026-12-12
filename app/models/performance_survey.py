"""
Staff Performance - staff surveys (guided questionnaires HR or an administrator builds and sends to a chosen audience).

Kept in its own module so the existing performance tables are untouched; main.py imports it next to app.models.performance so
create_all builds these three tables (nothing is altered on existing tables).

Anonymity: a survey is anonymous by default. An anonymous response row holds ONLY the answers (random id, no person, no time), and
who has answered is tracked separately on the invite. The two are never joined, so the answers cannot be traced to a person from
inside the application. A non-anonymous survey stores the person on the response.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.performance import _now, _uuid


class Survey(Base):
    __tablename__ = "surveys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(150))
    topic: Mapped[str | None] = mapped_column(String(120), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)  # the introduction staff read first
    status: Mapped[str] = mapped_column(String(10), default="draft")  # draft | open | closed
    anonymous: Mapped[bool] = mapped_column(Boolean, default=True)
    min_group: Mapped[int] = mapped_column(Integer, default=5)  # anonymous results for fewer people than this are hidden
    closes_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    audience: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # {all, unit_ids, region_ids, role_ids, profile_ids, exclude_profile_ids}
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_by_username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SurveyInvite(Base):
    """Who was asked, and whether they have answered. Never holds an answer."""

    __tablename__ = "survey_invites"
    __table_args__ = (Index("ix_survey_invite_unique", "survey_id", "profile_id", unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    survey_id: Mapped[str] = mapped_column(ForeignKey("surveys.id", ondelete="CASCADE"), index=True)
    profile_id: Mapped[str] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending | submitted
    submitted_on: Mapped[date | None] = mapped_column(Date, nullable=True)  # a day, not a time, so it cannot be matched to a response


class SurveyResponse(Base):
    """One person's answers. profile_id is filled only when the survey is NOT anonymous."""

    __tablename__ = "survey_responses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    survey_id: Mapped[str] = mapped_column(ForeignKey("surveys.id", ondelete="CASCADE"), index=True)
    profile_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    answers: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # {question_id: value}


class SurveyReminder(Base):
    """One row per time HR pressed "Remind". Holds a count only, never who; it makes the once-a-day limit possible."""

    __tablename__ = "survey_reminders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    survey_id: Mapped[str] = mapped_column(ForeignKey("surveys.id", ondelete="CASCADE"), index=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    recipients: Mapped[int] = mapped_column(Integer, default=0)
    sent_by_username: Mapped[str | None] = mapped_column(String(100), nullable=True)


class SurveyTemplate(Base):
    """A question set HR saved to start new surveys from. Questions only: no audience, no answers, nothing about people."""

    __tablename__ = "survey_templates"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(300), nullable=True)
    topic: Mapped[str | None] = mapped_column(String(120), nullable=True)
    intro: Mapped[str | None] = mapped_column(Text, nullable=True)
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_by_username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
