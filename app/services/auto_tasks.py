"""
Automatic tasks: things that need someone's attention are put on that person's Tasks list by
the system itself, and tick themselves off when the underlying work moves on.

  * A loan application assigned to an officer  -> "Contact <name>" for that officer
    (done when the application is contacted / approved / declined, cancelled if withdrawn,
    moved to the new person when it is reassigned).
  * A loan application with nobody assigned     -> "Assign <name>" for the branch office admin(s)
    of its branch (or left unassigned, which admins see under All tasks).
  * A new career application                    -> "Review application" for every active HR user.
  * A contact message                           -> "Reply to <name>" for whoever has the Contact Messages menu
    (done when someone marks it handled).
  * A performance appraisal                     -> whoever's turn it is (staff member, manager, RM/GM, CEO, HR)
    gets "Complete / sign appraisal", the appraisee gets "Acknowledge", HR gets "Resolve dispute".
  * Monthly performance chores (results due, figures to verify, overdue appraisals, check-ins) -> from the
    performance module's own reminder list, refreshed in the background.
  * Overdue / due-today tasks nudge their owner with an in-app notification (see run_housekeeping).

Rules that keep this safe:
  * Every public function swallows its own errors (and rolls back its own work), so a problem here
    can never fail an applicant's submission or a staff member's status change.
  * It is idempotent: calling it again for the same record changes nothing that is already right.
  * A person's own manual progress is never overwritten; the system only closes, cancels, or moves tasks.
"""

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.admin_user import AdminUser
from app.models.task import OPEN_TASK_STATUSES, Task, TaskUpdate

logger = logging.getLogger(__name__)

LOAN_CONTACT = "loan_contact"
LOAN_ASSIGN = "loan_assign"
CAREER_REVIEW = "career_review"

_NAIROBI = timezone(timedelta(hours=3))


def _today() -> date:
    return datetime.now(_NAIROBI).date()


def _log(db: Session, task: Task, note: str, old: str | None = None, new: str | None = None) -> None:
    db.add(TaskUpdate(task_id=task.id, author_id=None, note=note, old_status=old, new_status=new, progress=task.progress))


def _set_status(db: Session, task: Task, status: str, progress: int | None, note: str) -> None:
    old = task.status
    if old == status and (progress is None or progress == task.progress):
        return
    task.status = status
    if progress is not None:
        task.progress = progress
    if status == "done":
        task.progress = 100
        task.completed_at = datetime.now(timezone.utc)
    elif status != "done":
        task.completed_at = None
    _log(db, task, note, old if old != status else None, status if old != status else None)


def _sync(
    db: Session,
    *,
    source_type: str,
    source_id: str,
    assignees: list[str | None],
    title: str,
    description: str,
    priority: str,
    area: str,
    due: date | None,
    path: str,
    target: str,  # "open" | "in_progress" | "following_up" | "done" | "cancelled"
    reason: str,
    reopen_done: bool = False,  # the work is pending again (e.g. an appraisal returned to the staff member)
    refresh_title: bool = False,
    handover: bool = True,  # False for chores that are worded the same for everyone: each person's copy is their own, not a hand-over
) -> None:
    existing = db.query(Task).filter(Task.source_type == source_type, Task.source_id == source_id).all()
    wanted = set(assignees)

    # Anyone who is no longer meant to have it (reassigned) loses it, if it was still open.
    # (Not for per-person chores, where other people's tasks under the same source are simply THEIR copies.)
    for t in existing if handover else []:
        if t.assigned_to_id not in wanted and t.status in OPEN_TASK_STATUSES:
            _set_status(db, t, "cancelled", None, "Handed over to someone else.")

    by_person = {t.assigned_to_id: t for t in existing}
    for person in wanted:
        task = by_person.get(person)
        if task is None:
            if target in ("done", "cancelled"):
                continue  # nothing to track for work that is already finished
            task = Task(
                title=title,
                description=description,
                assigned_to_id=person,
                created_by_id=None,
                status="todo",
                priority=priority,
                area=area,
                progress=0,
                due_date=due,
                related_path=path,
                source_type=source_type,
                source_id=source_id,
            )
            db.add(task)
            db.flush()
            _log(db, task, "Created automatically: " + reason)
            if target in ("in_progress", "following_up") and not existing:  # a new owner of work someone else began starts fresh
                _set_status(db, task, "in_progress", 50 if target == "in_progress" else 75, "Work has started.")
            continue

        if target in ("done", "cancelled"):
            if task.status in OPEN_TASK_STATUSES:
                _set_status(db, task, target, None, reason)
            continue
        if task.status == "cancelled" or (task.status == "done" and reopen_done):
            _set_status(db, task, "todo", 0, "Back with this person.")
        if task.status in OPEN_TASK_STATUSES:
            if refresh_title and (task.title != title or task.description != description):
                task.title, task.description = title, description
            if target == "in_progress" and task.status == "todo":
                _set_status(db, task, "in_progress", max(task.progress, 50), "Work has started.")
            elif target == "following_up" and (task.status == "todo" or task.progress < 75):
                _set_status(db, task, "in_progress", max(task.progress, 75), "Client reached - waiting for a decision.")


def _branch_admin_ids(db: Session, branch_id: str | None) -> list[str]:
    if not branch_id:
        return []
    rows = db.query(AdminUser).filter(AdminUser.role == "branch_office_admin", AdminUser.is_active.is_(True)).all()
    return [u.id for u in rows if u.branch_id == branch_id or branch_id in (u.managed_branch_ids or [])]


def sync_loan_application(db: Session, loan) -> None:
    """Call after a loan application is created, assigned, reassigned or its status changes."""
    try:
        status = loan.status.value if hasattr(loan.status, "value") else str(loan.status)
        label = f"{loan.full_name} – {loan.product_name}"
        details = f"{loan.tier_label} · KSh {loan.amount:,.0f} · {loan.phone}"
        # "Contacted" is not the end: the loan stays on the officer's list until it is approved or declined.
        closed = status in ("approved", "declined", "withdrawn")
        target = (
            "cancelled" if status == "withdrawn" else "done" if closed
            else "following_up" if status == "contacted" else "in_progress" if status == "in_progress" else "open"
        )
        contact_title = f"Follow up {label} – awaiting decision" if status == "contacted" else f"Contact {label}"

        if loan.assigned_loan_officer_id:
            officer = [loan.assigned_loan_officer_id]
            _sync(
                db, source_type=LOAN_CONTACT, source_id=loan.id, assignees=officer, title=contact_title,
                description=details, priority="medium", area="loans", due=_today() + timedelta(days=1),
                path="/admin/loan-applications", target=target, reason=f"loan application {status.replace('_', ' ')}.",
                refresh_title=True,
            )
            # Somebody now owns it, so the "please assign it" task is finished.
            _sync(
                db, source_type=LOAN_ASSIGN, source_id=loan.id, assignees=_branch_admin_ids(db, loan.assigned_branch_id) or [None],
                title=f"Assign {label} to an officer", description=details, priority="medium", area="loans",
                due=None, path="/admin/loan-applications", target="done", reason="an officer has been assigned.",
            )
        else:
            # Nobody has it. A contact task from a previous owner (if any) is handed back.
            _sync(
                db, source_type=LOAN_CONTACT, source_id=loan.id, assignees=[], title=f"Contact {label}",
                description=details, priority="medium", area="loans", due=None,
                path="/admin/loan-applications", target="open", reason="",
            )
            _sync(
                db, source_type=LOAN_ASSIGN, source_id=loan.id, assignees=_branch_admin_ids(db, loan.assigned_branch_id) or [None],
                title=f"Assign {label} to an officer", description=details, priority="medium", area="loans",
                due=_today() + timedelta(days=1), path="/admin/loan-applications",
                target="done" if closed else "cancelled" if status == "withdrawn" else "open",
                reason="this application has no officer yet.",
            )
        db.commit()
    except Exception:  # noqa: BLE001 - must never break the request that triggered it
        db.rollback()
        logger.exception("Couldn't sync tasks for loan application %r", getattr(loan, "id", None))


def sync_career_application(db: Session, application) -> None:
    """Call after a career application is received or its status changes."""
    try:
        status = application.status.value if hasattr(application.status, "value") else str(application.status)
        target = "done" if status in ("shortlisted", "rejected", "hired") else "in_progress" if status == "reviewing" else "open"
        hr = [u.id for u in db.query(AdminUser).filter(AdminUser.role == "hr", AdminUser.is_active.is_(True)).all()]
        _sync(
            db, source_type=CAREER_REVIEW, source_id=application.id, assignees=hr or [None],
            title=f"Review application: {application.full_name} – {application.role}",
            description=f"{application.email} · {application.phone}", priority="medium", area="recruitment",
            due=_today() + timedelta(days=3), path="/admin/career-applications", target=target,
            reason=f"career application {status}.",
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't sync tasks for career application %r", getattr(application, "id", None))


# ---- contact messages -------------------------------------------------------------------------------------------------

CONTACT_REPLY = "contact_reply"
_SUBJECT_LABEL = {"loan-inquiry": "loan inquiry", "existing-loan": "existing loan", "complaint": "complaint", "other": "enquiry"}


def _contact_recipients(db: Session) -> list[str | None]:
    """Everyone (other than admins, who see all tasks anyway) whose role has the Contact Messages menu."""
    from app.services.role_permissions import get_effective_menus_for_role

    users = db.query(AdminUser).filter(AdminUser.is_active.is_(True), AdminUser.role != "admin").all()
    cache: dict[str, bool] = {}
    out: list[str | None] = []
    for u in users:
        if u.role not in cache:
            cache[u.role] = "/admin/contacts" in (get_effective_menus_for_role(db, u.role) or [])
        if cache[u.role]:
            out.append(u.id)
    return out or [None]


def sync_contact_message(db: Session, message) -> None:
    """Call after a contact message arrives or is marked handled / reopened."""
    try:
        subject = message.subject.value if hasattr(message.subject, "value") else str(message.subject)
        complaint = subject == "complaint"
        _sync(
            db, source_type=CONTACT_REPLY, source_id=message.id, assignees=_contact_recipients(db),
            title=f"Reply to {message.name} ({_SUBJECT_LABEL.get(subject, subject)})",
            description=f"{message.phone} · {message.email}\n\n{(message.message or '')[:400]}",
            priority="high" if complaint else "medium", area="operations",
            due=_today() + timedelta(days=1 if complaint else 2), path="/admin/contacts",
            target="done" if message.handled_at is not None else "open",
            reason="a customer message needs a reply." if message.handled_at is None else "the message was marked handled.",
            reopen_done=True,
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't sync tasks for contact message %r", getattr(message, "id", None))


# ---- performance appraisals -------------------------------------------------------------------------------------------

APPRAISAL_STEP = "appraisal_step"
APPRAISAL_ACK = "appraisal_ack"
APPRAISAL_DISPUTE = "appraisal_dispute"
_APPRAISAL_PATH = "/admin/performance/appraisals"
_STEP_TITLE = {
    "staff": "Complete your self-assessment", "manager": "Rate and sign appraisal", "csm": "Review and sign appraisal",
    "rm_gm": "Review and sign appraisal", "hr": "HR sign-off on appraisal", "ceo": "CEO sign-off on appraisal",
}


def _hr_ids(db: Session) -> list[str]:
    return [u.id for u in db.query(AdminUser).filter(AdminUser.role == "hr", AdminUser.is_active.is_(True)).all()]


def sync_appraisal(db: Session, ap, profile=None, resolver=None) -> None:
    """Call after an appraisal is created, submitted, signed, returned, reopened, acknowledged or disputed."""
    try:
        from app.models.performance import AppraisalDispute, StaffProfile
        from app.services.performance_appraisals import ActorResolver

        profile = profile or db.get(StaffProfile, ap.profile_id)
        if profile is None:
            return
        resolver = resolver or ActorResolver(db)

        def admin_ids(profile_ids) -> list[str]:
            ids = [i for (i,) in db.query(StaffProfile.admin_user_id).filter(StaffProfile.id.in_(list(profile_ids) or [""]), StaffProfile.admin_user_id.is_not(None)).all()]
            return [i for i in ids if db.query(AdminUser.id).filter(AdminUser.id == i, AdminUser.is_active.is_(True)).first()]

        name, period = profile.full_name, ap.period_key
        live = ap.status in ("draft", "in_review") and ap.current_step is not None
        step = ap.current_step if live else None

        # Whose turn is it? Same rule the appraisal screens use: the step's named people, else HR keeps it moving.
        if step == "staff":
            who = admin_ids([profile.id]) or admin_ids([profile.manager_id] if profile.manager_id else []) or _hr_ids(db)
        elif step == "hr":
            who = _hr_ids(db)
        elif step:
            who = admin_ids(resolver.actors(profile, step)) or _hr_ids(db)
        else:
            who = []
        mine = step == "staff" and profile.admin_user_id is not None and who == [profile.admin_user_id]
        step_title = (_STEP_TITLE.get(step or "", "Sign appraisal") if mine else
                      f"Complete {name}'s self-assessment" if step == "staff" else f"{_STEP_TITLE.get(step or '', 'Sign appraisal')}: {name}")
        step_title = f"{step_title} ({period})"
        if step is None:  # finished: whoever still had a step to do on it is released
            for t in db.query(Task).filter(Task.source_type == APPRAISAL_STEP, Task.source_id == ap.id, Task.status.in_(OPEN_TASK_STATUSES)).all():
                _set_status(db, t, "done", None, "This appraisal has moved on.")
        _sync(
            db, source_type=APPRAISAL_STEP, source_id=ap.id, assignees=who or [None], title=step_title,
            description=f"{name} · {period} · waiting on: {step or 'nobody'}", priority="medium", area="performance",
            due=_today() + timedelta(days=5), path=_APPRAISAL_PATH, target="open" if step else "done",
            reason="an appraisal is waiting for you." if step else "this appraisal has moved on.",
            reopen_done=True, refresh_title=True,
        )
        # A step that has passed on must not leave the previous person's task hanging (handled by _sync: unlisted
        # assignees lose their open task), and a finished appraisal closes everything above.

        # Finalised: the appraisee should read and acknowledge it.
        awaiting_ack = ap.status == "finalised" and ap.acknowledged_at is None and profile.admin_user_id is not None
        _sync(
            db, source_type=APPRAISAL_ACK, source_id=ap.id, assignees=[profile.admin_user_id] if profile.admin_user_id else [],
            title=f"Read and acknowledge your appraisal ({period})", description="Your appraisal has been finalised.",
            priority="medium", area="performance", due=_today() + timedelta(days=7), path=_APPRAISAL_PATH,
            target="open" if awaiting_ack else "done", reason="your appraisal is final." if awaiting_ack else "acknowledged.",
            reopen_done=True,
        )

        # Open disputes: HR must resolve them.
        open_disputes = db.query(AppraisalDispute).filter(AppraisalDispute.appraisal_id == ap.id, AppraisalDispute.status == "open").count()
        _sync(
            db, source_type=APPRAISAL_DISPUTE, source_id=ap.id, assignees=_hr_ids(db) or [None],
            title=f"Resolve appraisal dispute: {name} ({period})", description=f"{open_disputes} open dispute(s).",
            priority="high", area="performance", due=_today() + timedelta(days=3), path=_APPRAISAL_PATH,
            target="open" if open_disputes else "done", reason="a dispute was raised." if open_disputes else "no open disputes.",
            reopen_done=True, refresh_title=True,
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't sync tasks for appraisal %r", getattr(ap, "id", None))


# ---- performance module chores (results due, figures to verify, overdue appraisals, check-ins) ----------------------------

PERF_DUE = "perf_due"


def refresh_performance_tasks(db: Session) -> None:
    """Turns the performance module's own reminder list into tasks; tasks for chores that are done are closed."""
    import hashlib
    import re

    from app.services.performance_ops import due_items
    from app.services.performance_time import today_nairobi

    try:
        items = due_items(db, today_nairobi())
        live: set[tuple[str, str]] = set()
        for admin_id, rows in items.items():
            for row in rows:
                key = hashlib.md5((re.sub(r"\d+", "#", row["message"]) + "|" + row["link"]).encode()).hexdigest()[:32]
                live.add((key, admin_id))
                _sync(
                    db, source_type=PERF_DUE, source_id=key, assignees=[admin_id], title=row["message"][:200],
                    description="From the performance system's reminders.",
                    priority="high" if "overdue" in row["message"].lower() else "medium", area="performance",
                    due=None, path=row["link"], target="open", reason="the performance system flagged this.",
                    reopen_done=True, refresh_title=True, handover=False,
                )
        # Chores that no longer appear in the list are finished.
        for t in db.query(Task).filter(Task.source_type == PERF_DUE, Task.status.in_(OPEN_TASK_STATUSES)).all():
            if (t.source_id, t.assigned_to_id) not in live:
                _set_status(db, t, "done", None, "No longer flagged by the performance system.")
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't refresh performance tasks")


# ---- reminders and housekeeping ---------------------------------------------------------------------------------------

_housekeeping_lock = threading.Lock()
_last_housekeeping = 0.0
HOUSEKEEPING_EVERY_SECONDS = 600


def send_task_reminders(db: Session, today: date | None = None) -> int:
    """
    In-app nudge to the owner of a task that is due today, or overdue (again every 3 days while it stays overdue).
    Never more than one reminder per task per day. Returns how many were sent.
    """
    from app.services.internal_notifications import notify

    today = today or _today()
    sent = 0
    try:
        rows = (
            db.query(Task)
            .filter(Task.status.in_(OPEN_TASK_STATUSES), Task.assigned_to_id.is_not(None), Task.due_date.is_not(None), Task.due_date <= today)
            .limit(500).all()
        )
        for t in rows:
            last = t.last_reminded_on
            if t.due_date < today:
                if last is not None and (today - last).days < 3:
                    continue
                days = (today - t.due_date).days
                message = f"Overdue by {days} day{'s' if days != 1 else ''}: {t.title}"
            else:
                if last is not None and last >= today:
                    continue
                message = f"Due today: {t.title}"
            notify(db, recipient_admin_id=t.assigned_to_id, message=message[:900], link_path="/admin/tasks")
            t.last_reminded_on = today
            sent += 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't send task reminders")
    return sent


URGENT_NOTE_PREFIX = "Raised to Urgent"


def escalate_overdue_tasks(db: Session, today: date | None = None, after_days: int | None = None, batch: int = 1000) -> int:
    """
    An open task that is `after_days` or more past its due date is raised to Urgent, once, with a line in its activity.
    It never lowers anything, never touches done / cancelled tasks, and if a person later lowers the priority again it is
    not raised a second time (the activity line is what remembers). Returns how many tasks were raised.
    """
    from sqlalchemy import exists

    from app.config import get_settings

    days = get_settings().task_urgent_after_overdue_days if after_days is None else after_days
    if days <= 0:
        return 0
    today = today or _today()
    raised = 0
    try:
        already = exists().where(TaskUpdate.task_id == Task.id, TaskUpdate.note.like(f"{URGENT_NOTE_PREFIX}%"))
        rows = (
            db.query(Task)
            .filter(Task.status.in_(OPEN_TASK_STATUSES), Task.due_date.is_not(None), Task.due_date <= today - timedelta(days=days), Task.priority != "urgent", ~already)
            .limit(batch)
            .all()
        )
        for t in rows:
            late = (today - t.due_date).days
            t.priority = "urgent"
            db.add(TaskUpdate(task_id=t.id, author_id=None, note=f"{URGENT_NOTE_PREFIX}: overdue by {late} days.", progress=t.progress))
            raised += 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't raise overdue tasks to urgent")
        return 0
    return raised


def run_housekeeping(db: Session) -> None:
    """Everything that has to happen now and then rather than on a click. Safe to run any time, any number of times."""
    from app.config import get_settings

    if get_settings().performance_module_enabled:
        refresh_performance_tasks(db)
    escalate_overdue_tasks(db)
    send_task_reminders(db)


def maybe_run_housekeeping(db: Session) -> None:
    """
    There is no scheduler on this deployment, so the housekeeping rides on normal traffic: whichever staff request
    comes in first after 10 minutes of quiet runs it. Cheap when it isn't due, and it never raises.
    """
    global _last_housekeeping
    now = time.monotonic()
    if now - _last_housekeeping < HOUSEKEEPING_EVERY_SECONDS:
        return
    if not _housekeeping_lock.acquire(blocking=False):
        return
    try:
        if time.monotonic() - _last_housekeeping < HOUSEKEEPING_EVERY_SECONDS:
            return
        _last_housekeeping = time.monotonic()
        run_housekeeping(db)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Housekeeping failed")
    finally:
        _housekeeping_lock.release()


def backfill_open_work(db: Session) -> None:
    """
    Run once at startup: puts work that was already open before this feature existed onto the
    right lists. Only records that have no automatic task yet are touched, so it is cheap and repeatable.
    """
    from app.config import get_settings
    from app.models.career_application import CareerApplication, CareerApplicationStatus
    from app.models.contact import ContactMessage
    from app.models.loan_application import LoanApplication, LoanApplicationStatus

    kinds = (LOAN_CONTACT, LOAN_ASSIGN, CAREER_REVIEW, CONTACT_REPLY, APPRAISAL_STEP, APPRAISAL_ACK)
    try:
        have = {s for (s,) in db.query(Task.source_id).filter(Task.source_type.in_(kinds)).all()}
        open_loans = db.query(LoanApplication).filter(
            LoanApplication.status.in_((LoanApplicationStatus.pending, LoanApplicationStatus.assigned, LoanApplicationStatus.in_progress, LoanApplicationStatus.contacted))
        ).limit(2000).all()
        for loan in open_loans:
            if loan.id not in have:
                sync_loan_application(db, loan)
        open_careers = db.query(CareerApplication).filter(
            CareerApplication.status.in_((CareerApplicationStatus.received, CareerApplicationStatus.reviewing))
        ).limit(2000).all()
        for app_ in open_careers:
            if app_.id not in have:
                sync_career_application(db, app_)
        # Only recent unhandled messages: months-old ones would flood people with stale work.
        since = datetime.now(timezone.utc) - timedelta(days=14)
        for msg in db.query(ContactMessage).filter(ContactMessage.handled_at.is_(None), ContactMessage.created_at >= since).limit(500).all():
            if msg.id not in have:
                sync_contact_message(db, msg)
        if get_settings().performance_module_enabled:
            from app.models.performance import Appraisal

            for ap in db.query(Appraisal).filter(Appraisal.status.in_(("draft", "in_review"))).limit(2000).all():
                if ap.id not in have:
                    sync_appraisal(db, ap)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't backfill automatic tasks")


def drop_tasks_for(db: Session, source_type: str, source_id: str) -> None:
    """Removes the automatic tasks of a record that is being permanently deleted (they would point at nothing)."""
    try:
        ids = [i for (i,) in db.query(Task.id).filter(Task.source_type == source_type, Task.source_id == source_id).all()]
        if ids:
            db.query(TaskUpdate).filter(TaskUpdate.task_id.in_(ids)).delete(synchronize_session=False)
            db.query(Task).filter(Task.id.in_(ids)).delete(synchronize_session=False)
            db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't remove automatic tasks for %s %r", source_type, source_id)
