from datetime import date, datetime

from pydantic import BaseModel, Field, field_validator

from app.models.task import TASK_AREAS, TASK_PRIORITIES, TASK_STATUSES
from app.schemas.admin import PageMeta


def _clean_path(value: str | None) -> str | None:
    """Only ever an in-app link (starts with a single "/"), never an external URL."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not value.startswith("/") or value.startswith("//"):
        raise ValueError("related_path must be a page on this site, e.g. /admin/loan-applications")
    return value


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(None, max_length=5000)
    assigned_to_id: str | None = None
    priority: str = "medium"
    area: str = "general"
    due_date: date | None = None
    related_path: str | None = Field(None, max_length=200)

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Title can't be empty.")
        return v

    @field_validator("priority")
    @classmethod
    def _priority(cls, v: str) -> str:
        if v not in TASK_PRIORITIES:
            raise ValueError(f"priority must be one of: {', '.join(TASK_PRIORITIES)}")
        return v

    @field_validator("area")
    @classmethod
    def _area(cls, v: str) -> str:
        if v not in TASK_AREAS:
            raise ValueError(f"area must be one of: {', '.join(TASK_AREAS)}")
        return v

    @field_validator("related_path")
    @classmethod
    def _path(cls, v: str | None) -> str | None:
        return _clean_path(v)


class TaskPatch(BaseModel):
    """Every field optional - only what is sent is changed."""

    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=5000)
    assigned_to_id: str | None = None
    priority: str | None = None
    area: str | None = None
    due_date: date | None = None
    related_path: str | None = Field(None, max_length=200)
    status: str | None = None
    progress: int | None = Field(None, ge=0, le=100)
    note: str | None = Field(None, max_length=2000)

    @field_validator("title")
    @classmethod
    def _title(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("Title can't be empty.")
        return v

    @field_validator("priority")
    @classmethod
    def _priority(cls, v: str | None) -> str | None:
        if v is not None and v not in TASK_PRIORITIES:
            raise ValueError(f"priority must be one of: {', '.join(TASK_PRIORITIES)}")
        return v

    @field_validator("area")
    @classmethod
    def _area(cls, v: str | None) -> str | None:
        if v is not None and v not in TASK_AREAS:
            raise ValueError(f"area must be one of: {', '.join(TASK_AREAS)}")
        return v

    @field_validator("status")
    @classmethod
    def _status(cls, v: str | None) -> str | None:
        if v is not None and v not in TASK_STATUSES:
            raise ValueError(f"status must be one of: {', '.join(TASK_STATUSES)}")
        return v

    @field_validator("related_path")
    @classmethod
    def _path(cls, v: str | None) -> str | None:
        return _clean_path(v)


class TaskUpdateRead(BaseModel):
    id: str
    author_id: str | None = None
    author_name: str | None = None
    note: str | None = None
    old_status: str | None = None
    new_status: str | None = None
    progress: int | None = None
    created_at: datetime


class TaskRead(BaseModel):
    id: str
    title: str
    description: str | None = None
    status: str
    priority: str
    area: str
    progress: int
    due_date: date | None = None
    is_overdue: bool = False
    related_path: str | None = None
    auto: bool = False  # created by the system, not typed in by a person
    assigned_to_id: str | None = None
    assigned_to_name: str | None = None
    created_by_id: str | None = None
    created_by_name: str | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    # What the signed-in person may do with it (the server enforces these again on every request).
    can_edit: bool = False
    can_delete: bool = False
    can_reassign: bool = False
    read_only: bool = False  # true when the task is only visible because it belongs to someone on your team


class TaskLoanNote(BaseModel):
    id: str
    body: str
    author_name: str
    created_at: datetime


class TaskDetail(TaskRead):
    updates: list[TaskUpdateRead] = []
    loan_notes: list[TaskLoanNote] = []  # only filled for tasks that come from a loan application


class PaginatedTasks(BaseModel):
    meta: PageMeta
    items: list[TaskRead]


class TaskCreateResponse(BaseModel):
    success: bool = True
    data: TaskRead
