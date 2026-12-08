"""
Tasks module API (/api/admin/tasks).

Who sees what:
- admin: every task in the system (and the team workload view).
- everyone else: tasks assigned to them or created by them - never anyone else's.
- a manager who has been given "See the tasks of the people in my team" (Roles & Permissions): additionally, VIEW ONLY, the tasks assigned
  to the people in their own reporting line (scope "team"); they still cannot change those tasks.
A task outside that scope returns the same 404 as one that doesn't exist.

Any signed-in staff member can use it (it is not one of the configurable role menus): everyone
has things assigned to them. Non-admins can create tasks only for themselves; admins can assign
a task to anyone. The assignee (and the creator, and admins) update status, progress and notes.
"""

import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_user import AdminUser
from app.services.auto_tasks import maybe_run_housekeeping
from app.services.team_tasks import team_access
from app.models.career_application import CareerApplication, CareerApplicationStatus
from app.models.loan_application import LoanApplication, LoanApplicationStatus
from app.models.product_routing import SUGGESTED_ROLE_FOR_PRODUCT
from app.models.task import OPEN_TASK_STATUSES, TASK_AREAS, TASK_PRIORITIES, TASK_STATUSES, Task, TaskUpdate
from app.schemas.task import (
    PaginatedTasks,
    TaskCreate,
    TaskCreateResponse,
    TaskDetail,
    TaskLoanNote,
    TaskPatch,
    TaskRead,
    TaskUpdateRead,
)
from app.services.auth import get_current_admin, require_roles
from app.services.role_permissions import require_menu_access
from app.services.internal_notifications import notify
from app.services.pagination import page_meta

logger = logging.getLogger("bidii.tasks")

router = APIRouter(
    prefix="/api/admin/tasks", tags=["admin-tasks"], dependencies=[Depends(get_current_admin), Depends(require_menu_access("/admin/tasks"))]
)

AGENT_ROLES = ("loan_officer", *SUGGESTED_ROLE_FOR_PRODUCT.values())
# Loan applications still being worked (not yet approved / declined / withdrawn).
OPEN_LOAN_STATUSES = (
    LoanApplicationStatus.pending,
    LoanApplicationStatus.assigned,
    LoanApplicationStatus.contacted,
    LoanApplicationStatus.in_progress,
)
_NAIROBI = timezone(timedelta(hours=3))


def _today() -> date:
    return datetime.now(_NAIROBI).date()


def _escape_like(term: str) -> str:
    """Match % and _ typed by the user literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_admin(admin: AdminUser) -> bool:
    return admin.role == "admin"


# --------------------------------------------------------------------------- helpers

def _visible_tasks(db: Session, admin: AdminUser, scope: str):
    """Tasks this person may see, narrowed by `scope`: mine (assigned to me) | created | unassigned | all."""
    query = db.query(Task)
    if scope == "mine":
        return query.filter(Task.assigned_to_id == admin.id)
    if scope == "created":
        return query.filter(Task.created_by_id == admin.id)
    if scope == "team":
        access = team_access(db, admin)
        if not access.can_view:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have permission to see your team's tasks.")
        if not access.member_ids:
            return query.filter(False)  # noqa: E712 - no team: nothing, not everything
        return query.filter(Task.assigned_to_id.in_(access.member_ids))
    if scope == "unassigned":
        if not _is_admin(admin):
            return query.filter(False)  # noqa: E712 - only admins can see/pick up unassigned tasks
        return query.filter(Task.assigned_to_id.is_(None))
    # "all": admins get everything; others get what is theirs (assigned to or created by them).
    if _is_admin(admin):
        return query
    return query.filter(or_(Task.assigned_to_id == admin.id, Task.created_by_id == admin.id))


def _names(db: Session, ids: set[str]) -> dict[str, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    names = {u.id: u.username for u in db.query(AdminUser.id, AdminUser.username).filter(AdminUser.id.in_(ids)).all()}
    # Show the person's real name when their staff profile has one; otherwise fall back to the username (as before).
    try:
        from app.models.performance import StaffProfile

        rows = db.query(StaffProfile.admin_user_id, StaffProfile.full_name).filter(StaffProfile.admin_user_id.in_(ids)).all()
        for admin_id, full_name in rows:
            if full_name and full_name.strip():
                names[admin_id] = full_name.strip()
    except Exception:  # never let a name lookup break the tasks page
        logger.exception("Couldn't look up staff names for tasks")
    return names


def _is_overdue(task: Task) -> bool:
    return task.due_date is not None and task.status in OPEN_TASK_STATUSES and task.due_date < _today()


def _to_read(task: Task, names: dict[str, str], admin: AdminUser) -> TaskRead:
    is_admin = _is_admin(admin)
    is_creator = task.created_by_id == admin.id
    return TaskRead(
        id=task.id,
        title=task.title,
        description=task.description,
        status=task.status,
        priority=task.priority,
        area=task.area,
        progress=task.progress,
        due_date=task.due_date,
        is_overdue=_is_overdue(task),
        related_path=task.related_path,
        auto=task.source_type is not None,
        assigned_to_id=task.assigned_to_id,
        assigned_to_name=names.get(task.assigned_to_id) if task.assigned_to_id else None,
        created_by_id=task.created_by_id,
        created_by_name=names.get(task.created_by_id) if task.created_by_id else None,
        created_at=task.created_at,
        updated_at=task.updated_at,
        completed_at=task.completed_at,
        can_edit=is_admin or is_creator,
        can_delete=is_admin or is_creator,
        can_reassign=is_admin,
        # A task that is only visible because it belongs to someone on your team: look, don't touch.
        read_only=not (is_admin or is_creator or task.assigned_to_id == admin.id),
    )


def _reads(db: Session, tasks: list[Task], admin: AdminUser) -> list[TaskRead]:
    names = _names(db, {t.assigned_to_id for t in tasks if t.assigned_to_id} | {t.created_by_id for t in tasks if t.created_by_id})
    return [_to_read(t, names, admin) for t in tasks]


def _get_visible_task(db: Session, admin: AdminUser, task_id: str) -> Task:
    task = _visible_tasks(db, admin, "all").filter(Task.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
    return task


def _get_readable_task(db: Session, admin: AdminUser, task_id: str) -> Task:
    """A task this person may OPEN: one they may act on (see _get_visible_task), or - view only - one belonging to someone in their team."""
    task = _visible_tasks(db, admin, "all").filter(Task.id == task_id).first()
    if task is not None:
        return task
    task = db.query(Task).filter(Task.id == task_id).first()
    if task is not None and task.assigned_to_id:
        access = team_access(db, admin)
        if access.can_view and task.assigned_to_id in access.member_ids:
            return task
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")


def _get_actionable_task(db: Session, admin: AdminUser, task_id: str) -> Task:
    """For changes: the same rule as before, but a team member's task answers 'view only' instead of pretending it doesn't exist."""
    try:
        return _get_visible_task(db, admin, task_id)
    except HTTPException:
        _get_readable_task(db, admin, task_id)  # raises the same 404 if it is not theirs to read either
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This task belongs to someone on your team. You can view it, but only they (or an admin) can change it.")


def _active_admin(db: Session, admin_id: str) -> AdminUser:
    user = db.query(AdminUser).filter(AdminUser.id == admin_id).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No admin user with that id.")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{user.username}'s account is deactivated and can't be given tasks.")
    return user


def _notify(db: Session, recipient_id: str | None, message: str) -> None:
    """In-app notification; never lets a notification problem break the task action."""
    if not recipient_id:
        return
    try:
        notify(db, recipient_admin_id=recipient_id, message=message, link_path="/admin/tasks")
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't create task notification for admin %r", recipient_id)


# --------------------------------------------------------------------------- list / summary

@router.get("", response_model=PaginatedTasks)
def list_tasks(
    scope: str = Query("mine", pattern="^(mine|created|all|unassigned|team)$"),
    status_filter: str | None = Query(None, alias="status", description="A task status, or 'open' for every unfinished one."),
    priority: str | None = None,
    area: str | None = None,
    assignee: str | None = Query(None, description="Admins (and, within the team tab, managers): a user id to see just that person's tasks."),
    overdue: bool = False,
    q: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> PaginatedTasks:
    maybe_run_housekeeping(db)  # reminders + performance chores; at most every 10 minutes, never raises
    query = _visible_tasks(db, current_admin, scope)

    if status_filter:
        if status_filter == "open":
            query = query.filter(Task.status.in_(OPEN_TASK_STATUSES))
        elif status_filter in TASK_STATUSES:
            query = query.filter(Task.status == status_filter)
        else:
            raise HTTPException(status_code=422, detail=f"status must be 'open' or one of: {', '.join(TASK_STATUSES)}")
    if priority:
        if priority not in TASK_PRIORITIES:
            raise HTTPException(status_code=422, detail=f"priority must be one of: {', '.join(TASK_PRIORITIES)}")
        query = query.filter(Task.priority == priority)
    if area:
        if area not in TASK_AREAS:
            raise HTTPException(status_code=422, detail=f"area must be one of: {', '.join(TASK_AREAS)}")
        query = query.filter(Task.area == area)
    if assignee and (_is_admin(current_admin) or scope == "team"):  # in the team tab the query is already limited to the team
        query = query.filter(Task.assigned_to_id == assignee)
    if overdue:
        query = query.filter(Task.due_date.is_not(None), Task.due_date < _today(), Task.status.in_(OPEN_TASK_STATUSES))
    if q:
        for term in q.strip().split()[:6]:
            like = f"%{_escape_like(term)}%"
            query = query.filter(or_(Task.title.ilike(like, escape="\\"), Task.description.ilike(like, escape="\\")))

    total = query.count()
    finished_last = case((Task.status.in_(OPEN_TASK_STATUSES), 0), else_=1)
    no_due_last = case((Task.due_date.is_(None), 1), else_=0)
    tasks = (
        query.order_by(finished_last, no_due_last, Task.due_date.asc(), Task.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return PaginatedTasks(meta=page_meta(page, page_size, total), items=_reads(db, tasks, current_admin))


def _loan_scope(db: Session, admin: AdminUser):
    """Loan applications this person may see - same rule as the Loan Applications page."""
    query = db.query(LoanApplication)
    if _is_admin(admin):
        return query
    if admin.role == "branch_office_admin":
        return query.filter(LoanApplication.assigned_branch_id.in_(admin.managed_branch_ids or []))
    return query.filter(LoanApplication.assigned_loan_officer_id == admin.id)  # agents and everyone else: only theirs


@router.get("/summary")
def tasks_summary(
    scope: str = Query("mine", pattern="^(mine|created|all|unassigned|team)$"),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> dict:
    maybe_run_housekeeping(db)
    """Headline numbers for the Tasks page: task counts + progress for the chosen scope, and how the
    platform's own work (loan applications, and for admin/HR career applications) is progressing."""
    base = _visible_tasks(db, current_admin, scope)
    rows = base.with_entities(Task.status, func.count(Task.id)).group_by(Task.status).all()
    by_status = {s: 0 for s in TASK_STATUSES}
    by_status.update({s: c for s, c in rows})
    open_filter = Task.status.in_(OPEN_TASK_STATUSES)
    today = _today()
    overdue = base.filter(open_filter, Task.due_date.is_not(None), Task.due_date < today).count()
    due_soon = base.filter(open_filter, Task.due_date.is_not(None), Task.due_date >= today, Task.due_date <= today + timedelta(days=7)).count()
    avg_open = base.filter(open_filter).with_entities(func.avg(Task.progress)).scalar()
    total_counted = sum(c for s, c in by_status.items() if s != "cancelled")

    loan_rows = _loan_scope(db, current_admin).with_entities(LoanApplication.status, func.count(LoanApplication.id)).group_by(LoanApplication.status).all()
    loans = {s.value: 0 for s in LoanApplicationStatus}
    loans.update({s.value: c for s, c in loan_rows})
    loans_total = sum(loans.values())
    loans_closed = loans["approved"] + loans["declined"] + loans["withdrawn"]

    platform: dict = {
        "loan_applications": {
            "by_status": loans,
            "total": loans_total,
            "open": loans_total - loans_closed,
            "percent_closed": round(100 * loans_closed / loans_total) if loans_total else 0,
        }
    }
    if _is_admin(current_admin) or current_admin.role == "hr":
        c_rows = db.query(CareerApplication.status, func.count(CareerApplication.id)).group_by(CareerApplication.status).all()
        careers = {s.value: 0 for s in CareerApplicationStatus}
        careers.update({s.value: c for s, c in c_rows})
        c_total = sum(careers.values())
        c_done = careers["shortlisted"] + careers["rejected"] + careers["hired"]
        platform["career_applications"] = {
            "by_status": careers,
            "total": c_total,
            "open": c_total - c_done,
            "percent_closed": round(100 * c_done / c_total) if c_total else 0,
        }

    return {
        "scope": scope,
        "tasks": {
            "by_status": by_status,
            "total": sum(by_status.values()),
            "open": sum(by_status[s] for s in OPEN_TASK_STATUSES),
            "overdue": overdue,
            "due_soon": due_soon,
            "average_open_progress": round(avg_open) if avg_open is not None else 0,
            "percent_done": round(100 * by_status["done"] / total_counted) if total_counted else 0,
        },
        "platform": platform,
    }


def _workload_people(db: Session, users: list[AdminUser], only_ids: set[str] | None = None) -> list[dict]:
    """What each of `users` has on, across tasks and assigned loan applications (`only_ids`: count just those people's work)."""
    today = _today()

    def limit(q, column):
        return q if only_ids is None else q.filter(column.in_(only_ids))

    task_rows = limit(db.query(Task.assigned_to_id, Task.status, func.count(Task.id)).filter(Task.assigned_to_id.is_not(None)), Task.assigned_to_id).group_by(Task.assigned_to_id, Task.status).all()
    per_user: dict[str, dict] = {}
    for uid, st, count in task_rows:
        per_user.setdefault(uid, {})[st] = count
    overdue_rows = (
        limit(db.query(Task.assigned_to_id, func.count(Task.id)), Task.assigned_to_id)
        .filter(Task.assigned_to_id.is_not(None), Task.status.in_(OPEN_TASK_STATUSES), Task.due_date.is_not(None), Task.due_date < today)
        .group_by(Task.assigned_to_id)
        .all()
    )
    overdue = dict(overdue_rows)
    avg_rows = (
        limit(db.query(Task.assigned_to_id, func.avg(Task.progress)), Task.assigned_to_id)
        .filter(Task.assigned_to_id.is_not(None), Task.status.in_(OPEN_TASK_STATUSES))
        .group_by(Task.assigned_to_id)
        .all()
    )
    avg_progress = {uid: round(v) for uid, v in avg_rows if v is not None}
    loan_rows = (
        limit(db.query(LoanApplication.assigned_loan_officer_id, func.count(LoanApplication.id)), LoanApplication.assigned_loan_officer_id)
        .filter(LoanApplication.assigned_loan_officer_id.is_not(None), LoanApplication.status.in_(OPEN_LOAN_STATUSES))
        .group_by(LoanApplication.assigned_loan_officer_id)
        .all()
    )
    open_loans = dict(loan_rows)

    full_names = {uid: n for uid, n in _names(db, {u.id for u in users}).items()}
    people = []
    for u in users:
        counts = per_user.get(u.id, {})
        open_tasks = sum(counts.get(s, 0) for s in OPEN_TASK_STATUSES)
        people.append(
            {
                "user_id": u.id,
                "username": u.username,
                "full_name": full_names.get(u.id) if full_names.get(u.id) != u.username else None,
                "role": u.role,
                "open_tasks": open_tasks,
                "in_progress": counts.get("in_progress", 0),
                "blocked": counts.get("blocked", 0),
                "done": counts.get("done", 0),
                "overdue": overdue.get(u.id, 0),
                "average_progress": avg_progress.get(u.id, 0),
                "open_loan_applications": open_loans.get(u.id, 0),
            }
        )
    people.sort(key=lambda p: (-(p["open_tasks"] + p["open_loan_applications"]), p["username"].lower()))
    return people


@router.get("/workload", dependencies=[Depends(require_roles("admin"))])
def team_workload(db: Session = Depends(get_db)) -> dict:
    """Admin only: what each active person has on, across tasks and assigned loan applications."""
    users = db.query(AdminUser).filter(AdminUser.is_active.is_(True)).order_by(AdminUser.username.asc()).all()
    people = _workload_people(db, users)
    unassigned = db.query(Task).filter(Task.assigned_to_id.is_(None), Task.status.in_(OPEN_TASK_STATUSES)).count()
    return {"people": people, "unassigned_open_tasks": unassigned}


@router.get("/team-access")
def my_team_access(db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> dict:
    """What the signed-in person may do with their team on the Tasks page (the page uses it to show the team tabs; the server still checks every request)."""
    access = team_access(db, current_admin)
    return {"can_view": access.can_view, "can_assign": access.can_assign, "team_size": len(access.member_ids), "members": access.members}


@router.get("/workload/team")
def my_team_workload(db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> dict:
    """The workload table for the people in the signed-in manager's own team (same columns as the admin one, just their team)."""
    access = team_access(db, current_admin)
    if not access.can_view:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have permission to see your team's tasks.")
    users = db.query(AdminUser).filter(AdminUser.id.in_(access.member_ids), AdminUser.is_active.is_(True)).order_by(AdminUser.username.asc()).all() if access.member_ids else []
    return {"people": _workload_people(db, users, set(access.member_ids)), "unassigned_open_tasks": None}


@router.get("/assignments")
def my_assignments(
    user_id: str | None = Query(None, description="Admins only: see another person's assignments."),
    limit: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> dict:
    """Loan applications assigned to you that still need work - your 'assignments' on the platform."""
    target_id = current_admin.id
    if user_id and user_id != current_admin.id:
        if not _is_admin(current_admin):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only see your own assignments.")
        target_id = user_id
    query = db.query(LoanApplication).filter(LoanApplication.assigned_loan_officer_id == target_id, LoanApplication.status.in_(OPEN_LOAN_STATUSES))
    total = query.count()
    rows = query.order_by(LoanApplication.created_at.desc()).limit(limit).all()
    return {
        "total": total,
        "items": [
            {
                "id": r.id,
                "full_name": r.full_name,
                "phone": r.phone,
                "product_name": r.product_name,
                "tier_label": r.tier_label,
                "amount": r.amount,
                "status": r.status.value if hasattr(r.status, "value") else r.status,
                "created_at": r.created_at,
                "link_path": "/admin/loan-applications",
            }
            for r in rows
        ],
    }


# --------------------------------------------------------------------------- create / read / update / delete

@router.post("", response_model=TaskCreateResponse, status_code=status.HTTP_201_CREATED)
def create_task(payload: TaskCreate, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> TaskCreateResponse:
    if _is_admin(current_admin):
        assignee_id = payload.assigned_to_id  # may be None = unassigned
        if assignee_id:
            _active_admin(db, assignee_id)
    else:
        assignee_id = current_admin.id
        if payload.assigned_to_id not in (None, current_admin.id):
            # Only someone given "Give tasks to the people in my team" may do this, and only for their own team.
            access = team_access(db, current_admin)
            if not (access.can_assign and payload.assigned_to_id in access.member_ids):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only create tasks for yourself.")
            _active_admin(db, payload.assigned_to_id)
            assignee_id = payload.assigned_to_id

    task = Task(
        title=payload.title,
        description=(payload.description or "").strip() or None,
        assigned_to_id=assignee_id,
        created_by_id=current_admin.id,
        priority=payload.priority,
        area=payload.area,
        due_date=payload.due_date,
        related_path=payload.related_path,
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    if assignee_id and assignee_id != current_admin.id:
        _notify(db, assignee_id, f"{current_admin.username} assigned you a task: {task.title}")
    return TaskCreateResponse(data=_reads(db, [task], current_admin)[0])


def _loan_notes_for(db: Session, task: Task, admin: AdminUser) -> list[TaskLoanNote]:
    """Internal notes of the loan application behind a loan task, newest first. Only for people who may see that application's notes."""
    if task.source_type not in ("loan_contact", "loan_assign") or not task.source_id:
        return []
    try:
        from app.models.loan_application_note import LoanApplicationNote
        from app.routers.admin import _assert_can_touch_application

        loan = db.query(LoanApplication).filter(LoanApplication.id == task.source_id).first()
        if loan is None:
            return []
        try:
            _assert_can_touch_application(loan, admin, db)
        except HTTPException:
            return []
        rows = (
            db.query(LoanApplicationNote)
            .filter(LoanApplicationNote.loan_application_id == loan.id)
            .order_by(LoanApplicationNote.created_at.desc())
            .limit(50)
            .all()
        )
        return [TaskLoanNote(id=n.id, body=n.body, author_name=n.author_name, created_at=n.created_at) for n in rows]
    except Exception:
        logger.exception("Couldn't load loan notes for task %s", task.id)
        return []


@router.get("/{task_id}", response_model=TaskDetail)
def get_task(task_id: str, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> TaskDetail:
    task = _get_readable_task(db, current_admin, task_id)
    updates = db.query(TaskUpdate).filter(TaskUpdate.task_id == task.id).order_by(TaskUpdate.created_at.desc()).all()
    names = _names(db, {u.author_id for u in updates if u.author_id})
    base = _reads(db, [task], current_admin)[0]
    return TaskDetail(
        **base.model_dump(),
        loan_notes=_loan_notes_for(db, task, current_admin),
        updates=[
            TaskUpdateRead(
                id=u.id,
                author_id=u.author_id,
                author_name=names.get(u.author_id) if u.author_id else None,
                note=u.note,
                old_status=u.old_status,
                new_status=u.new_status,
                progress=u.progress,
                created_at=u.created_at,
            )
            for u in updates
        ],
    )


_CONTENT_FIELDS = ("title", "description", "priority", "area", "due_date", "related_path")


@router.patch("/{task_id}", response_model=TaskDetail)
def update_task(task_id: str, payload: TaskPatch, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> TaskDetail:
    task = _get_actionable_task(db, current_admin, task_id)
    sent = payload.model_fields_set
    is_admin = _is_admin(current_admin)
    can_edit_content = is_admin or task.created_by_id == current_admin.id

    # Who may change what: content = admin or creator; reassigning = admin; status / progress / notes = anyone who can see it.
    if any(f in sent for f in _CONTENT_FIELDS) and not can_edit_content:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the person who created this task, or an admin, can edit its details.")
    if "assigned_to_id" in sent and payload.assigned_to_id != task.assigned_to_id and not is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only an admin can reassign a task.")

    old_status, old_progress, old_assignee = task.status, task.progress, task.assigned_to_id

    if "title" in sent and payload.title is not None:
        task.title = payload.title
    if "description" in sent:
        task.description = (payload.description or "").strip() or None
    if "priority" in sent and payload.priority is not None:
        task.priority = payload.priority
    if "area" in sent and payload.area is not None:
        task.area = payload.area
    if "due_date" in sent:
        task.due_date = payload.due_date
    if "related_path" in sent:
        task.related_path = payload.related_path
    if "assigned_to_id" in sent:
        if payload.assigned_to_id:
            _active_admin(db, payload.assigned_to_id)
        task.assigned_to_id = payload.assigned_to_id

    # Status and progress move together: done = 100%, 100% = done, any progress on a not-started task starts it.
    new_status = payload.status if payload.status is not None else task.status
    new_progress = payload.progress if payload.progress is not None else task.progress
    if payload.status == "done":
        new_progress = 100
    elif payload.progress == 100 and payload.status is None and new_status in OPEN_TASK_STATUSES:
        new_status = "done"
    elif payload.status is None and payload.progress is not None and payload.progress < 100 and new_status == "done":
        new_status = "in_progress" if payload.progress > 0 else "todo"  # lowering progress reopens it
    elif payload.progress is not None and payload.progress > 0 and new_status == "todo" and payload.status is None:
        new_status = "in_progress"
    if old_status == "done" and new_status != "done" and payload.progress is None and new_progress == 100:
        new_progress = 90  # reopened: no longer complete
    task.status, task.progress = new_status, new_progress
    if new_status == "done" and old_status != "done":
        task.completed_at = datetime.now(timezone.utc)
    elif new_status != "done":
        task.completed_at = None

    note = (payload.note or "").strip() or None
    if note or new_status != old_status or new_progress != old_progress:
        db.add(
            TaskUpdate(
                task_id=task.id,
                author_id=current_admin.id,
                note=note,
                old_status=old_status if new_status != old_status else None,
                new_status=new_status if new_status != old_status else None,
                progress=new_progress if new_progress != old_progress else None,
            )
        )
    db.commit()
    db.refresh(task)

    if task.assigned_to_id and task.assigned_to_id != old_assignee and task.assigned_to_id != current_admin.id:
        _notify(db, task.assigned_to_id, f"{current_admin.username} assigned you a task: {task.title}")
    if new_status == "done" and old_status != "done" and task.created_by_id and task.created_by_id != current_admin.id:
        _notify(db, task.created_by_id, f"{current_admin.username} completed the task: {task.title}")

    return get_task(task.id, db, current_admin)


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_task(task_id: str, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> None:
    task = _get_actionable_task(db, current_admin, task_id)
    if not (_is_admin(current_admin) or task.created_by_id == current_admin.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the person who created this task, or an admin, can delete it.")
    db.query(TaskUpdate).filter(TaskUpdate.task_id == task.id).delete(synchronize_session=False)
    db.delete(task)
    db.commit()
