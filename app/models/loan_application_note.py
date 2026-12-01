import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class LoanApplicationNote(Base):
    """
    One internal note on a loan application, written by staff while they work it
    (e.g. "Called twice, no answer - try after 5pm", "Waiting for payslip").

    Notes are an append-only log rather than a single editable text box, so several
    people (admin, branch office admin, loan officer / agent) can each leave their
    own dated entry and nobody overwrites anyone else's. They are internal only -
    never returned by any public endpoint.

    author_id is deliberately NOT a foreign key, and author_name / author_role are
    stored as a snapshot: if the author's account is later renamed or permanently
    deleted, the note and who wrote it must still make sense.
    """

    __tablename__ = "loan_application_notes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    loan_application_id: Mapped[str] = mapped_column(
        ForeignKey("loan_applications.id", ondelete="CASCADE"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    author_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    author_name: Mapped[str] = mapped_column(String(100))
    author_role: Mapped[str | None] = mapped_column(String(30), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True
    )
