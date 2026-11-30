from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.models.training import TRAINING_CATEGORIES


def clean_url(value: str | None) -> str | None:
    """Only ever an http(s) link - never javascript:, data: or a file path."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not (value.lower().startswith("https://") or value.lower().startswith("http://")):
        raise ValueError("Links must start with https://")
    return value


class TrainingPatch(BaseModel):
    """Every field optional - only what is sent changes."""

    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=5000)
    category: str | None = None
    external_url: str | None = Field(None, max_length=600)
    audience_roles: list[str] | None = None
    requires_ack: bool | None = None
    is_published: bool | None = None
    sort_order: int | None = Field(None, ge=0, le=100000)
    # Ask everyone to acknowledge again (e.g. the rules changed), without replacing the file.
    new_version: bool = False

    @field_validator("title")
    @classmethod
    def _title(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("Title can't be empty.")
        return v

    @field_validator("category")
    @classmethod
    def _category(cls, v: str | None) -> str | None:
        if v is not None and v not in TRAINING_CATEGORIES:
            raise ValueError(f"category must be one of: {', '.join(TRAINING_CATEGORIES)}")
        return v

    @field_validator("external_url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        return clean_url(v)


class TrainingRead(BaseModel):
    id: str
    title: str
    description: str | None = None
    category: str
    category_label: str
    kind: str
    file_name: str | None = None
    file_size: int | None = None
    external_url: str | None = None
    audience_roles: list[str] = []
    requires_ack: bool
    version: int
    is_published: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime
    # For the signed-in person:
    acknowledged: bool = False
    acknowledged_at: datetime | None = None
    can_manage: bool = False


class TrainingList(BaseModel):
    items: list[TrainingRead]
    counts: dict[str, int]
    categories: dict[str, str]


class AckPerson(BaseModel):
    user_id: str
    username: str
    role: str
    acknowledged: bool
    acknowledged_at: datetime | None = None
