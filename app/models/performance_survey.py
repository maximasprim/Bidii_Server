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


class SurveyCampaign(Base):
    """A campaign HR puts in front of staff (an awareness drive, a reminder to take part, an announcement), optionally pointing at a survey.
    Text only: nothing here is about a person, and nobody's reading of it is tracked."""

    __tablename__ = "survey_campaigns"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(120))
    summary: Mapped[str | None] = mapped_column(String(300), nullable=True)  # the short line shown on the card
    body: Mapped[str | None] = mapped_column(Text, nullable=True)  # the full message, plain text with line breaks
    theme: Mapped[str] = mapped_column(String(12), default="ember")
    status: Mapped[str] = mapped_column(String(12), default="draft")  # draft | published (live/scheduled/ended is worked out from the dates)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    notify: Mapped[bool] = mapped_column(Boolean, default=True)  # send a bell notification the first time it goes live
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    starts_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    ends_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    audience: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    survey_id: Mapped[str | None] = mapped_column(ForeignKey("surveys.id", ondelete="SET NULL"), nullable=True)
    link_label: Mapped[str | None] = mapped_column(String(40), nullable=True)
    link_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_by_username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SurveyCampaignWinner(Base):
    """Someone (or a branch or team) HR names as a winner of a campaign. Photos hang off it through SurveyCampaignMedia.winner_id."""

    __tablename__ = "survey_campaign_winners"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("survey_campaigns.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    award: Mapped[str | None] = mapped_column(String(120), nullable=True)  # e.g. "Branch of the month"
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SurveyCampaignMedia(Base):
    """An image or a video attached to a campaign (winner_id empty) or to one of its winners. The file itself is in the private bucket."""

    __tablename__ = "survey_campaign_media"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("survey_campaigns.id", ondelete="CASCADE"), index=True)
    winner_id: Mapped[str | None] = mapped_column(ForeignKey("survey_campaign_winners.id", ondelete="CASCADE"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(8))  # image | video
    path: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(40))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    caption: Mapped[str | None] = mapped_column(String(200), nullable=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SurveyCampaignRound(Base):
    """A round of winners inside a campaign: a month, a quarter, or the FINAL winners of a long-running campaign.
    HR prepares a round as a draft and announces it; staff only see announced rounds."""

    __tablename__ = "survey_campaign_rounds"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("survey_campaigns.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(80))  # "January 2026", "Q1", "Final winners"
    kind: Mapped[str] = mapped_column(String(8), default="period")  # period | final
    position: Mapped[int] = mapped_column(Integer, default=0)
    announced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SurveyCampaignRoundWinner(Base):
    """Puts a winner in a round. (A separate table, so the winners table itself is never altered. A winner with no row here is a plain, always-visible winner.)"""

    __tablename__ = "survey_campaign_round_winners"

    winner_id: Mapped[str] = mapped_column(ForeignKey("survey_campaign_winners.id", ondelete="CASCADE"), primary_key=True)
    round_id: Mapped[str] = mapped_column(ForeignKey("survey_campaign_rounds.id", ondelete="CASCADE"), index=True)
