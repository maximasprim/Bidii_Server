from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LoanApplicationNoteCreate(BaseModel):
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def _strip_and_require_text(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A note can't be empty.")
        return v


class LoanApplicationNoteRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    loan_application_id: str
    body: str
    author_id: str | None = None
    author_name: str
    author_role: str | None = None
    created_at: datetime


class LoanApplicationNoteSummary(BaseModel):
    """Compact preview of the newest note, shown in the Loan Applications table row."""

    body: str
    author_name: str
    created_at: datetime
