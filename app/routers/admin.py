import logging
import math
from typing import Literal
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from app.config import get_settings
from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.branch import Branch
from app.models.career_application import CareerApplication, CareerApplicationStatus
from app.models.contact import ContactMessage
from app.models.loan_application import LoanApplication, LoanApplicationStatus
from app.models.loan_application_note import LoanApplicationNote
from app.models.ats import ATSAuditLog, ATSBatchJob, ATSRecruiterNote, ATSScreeningResult
from app.models.internal_notification import InternalNotification
from app.models.notification import NotificationLog
from app.models.product_routing import SUGGESTED_ROLE_FOR_PRODUCT, ProductRoutingAgent, ProductRoutingAssignment
from app.models.task import Task, TaskUpdate
from app.models.training import TrainingAcknowledgment, TrainingMaterial
from app.schemas.admin import (
    DashboardStats,
    LoanApplicationAssignRequest,
    PageMeta,
    PaginatedCareerApplications,
    PaginatedContacts,
    PaginatedLoanApplications,
    ProductBreakdown,
    StatusUpdate,
)
from app.schemas.admin_user import (
    AdminUserCreate,
    AdminUserCreateResponse,
    AdminUserHardDeleteResponse,
    AdminUserListResponse,
    AdminUserRead,
    AdminUserUpdate,
    AdminUserUpdateResponse,
)
from app.schemas.career_application import CareerApplicationRead
from app.schemas.contact import ContactHandledUpdate, ContactRead
from app.schemas.loan_application import LoanApplicationRead
from app.schemas.loan_application_note import LoanApplicationNoteCreate, LoanApplicationNoteRead
from app.services.auth import get_current_admin, hash_password, require_roles
from app.services.internal_notifications import notify_branch_of_rerouted_application, notify_officer_of_manual_assignment
from app.services.auto_tasks import drop_tasks_for, sync_career_application, sync_contact_message, sync_loan_application
from app.services.loan_search import apply_assignee_filter, apply_branch_filter, apply_loan_search
from app.services.loan_application_presenter import to_loan_application_list_items, to_loan_application_read
from app.services.notifications import maybe_auto_notify
from app.services import access_roles, audit_trail
from app.services.role_permissions import PERFORMANCE_ROLE, get_effective_menus_for_role, require_any_menu, require_menu_access
from app.services.storage import supabase, BUCKET

settings = get_settings()
logger = logging.getLogger("bidii.admin")

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(get_current_admin)])

# Every role that's an "individual application assignee" rather than a
# branch-wide role: loan_officer (branch-tied, manually assignable) plus
# every role SUGGESTED_ROLE_FOR_PRODUCT names as a per-product routing
# target (check_off_agent, logbook_agent, rental_loan_agent,
# sme_loan_agent, mobile_loan_agent, ...). Derived from
# app/models/product_routing.py rather than listed out by hand here so
# that adding a new routable product there automatically extends every
# place in this file that needs to recognise its agent role too - see
# list_loan_applications, _assert_can_touch_application, and the
# assign-officer endpoint below, all of which used to each hard-code
# their own copy of this tuple.
AGENT_ROLES = ("loan_officer", *SUGGESTED_ROLE_FOR_PRODUCT.values())


def _page_meta(page: int, page_size: int, total: int) -> PageMeta:
    total_pages = max(1, math.ceil(total / page_size))
    return PageMeta(page=page, page_size=page_size, total=total, total_pages=total_pages)


@router.get("/stats", response_model=DashboardStats, dependencies=[Depends(require_menu_access("/admin"))])
def get_dashboard_stats(
    db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)
) -> DashboardStats:
    """
    admin/hr/marketing_manager see company-wide figures, unrestricted -
    unchanged from before. branch_office_admin and loan_officer see only
    their own branch's loan figures - contacts and career-application
    stats are zeroed out for them entirely, since those aren't areas
    either role has menu access to anyway (see DEFAULT_MENU_ACCESS) and
    showing them numbers for data they can't open would just be
    confusing, not useful.

    "Their own branch's loan figures" means: branch_office_admin sees
    every application across all of managed_branch_ids (their whole
    area), loan_officer sees every application at their single home
    branch (branch_id) - not narrowed further to only applications
    assigned to them personally. That's a deliberate difference from the
    Loan Applications list page, which does scope a loan_officer down to
    just their own assigned queue - the list is "what do I need to work
    on", the Overview here is "how is my branch doing", and those are
    reasonably different questions with different scopes.
    """
    seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)

    branch_scoped = current_admin.role in ("branch_office_admin", "loan_officer")
    no_contacts = no_careers = False  # only a custom role can have these hidden (set below)
    loan_base = db.query(LoanApplication)
    if current_admin.role == "branch_office_admin":
        loan_base = loan_base.filter(LoanApplication.assigned_branch_id.in_(current_admin.managed_branch_ids or []))
    elif current_admin.role == "loan_officer":
        loan_base = loan_base.filter(LoanApplication.assigned_branch_id == current_admin.branch_id)
    elif access_roles.is_custom_role(db, current_admin.role) or current_admin.role == PERFORMANCE_ROLE:
        # A custom role (and the own-performance "staff" login, which only ever gets its own applications) only gets figures for areas it can open: loans per its "loan view", contacts / careers per its menus.
        # (Built-in roles keep exactly the figures they always had.)
        loan_base = access_roles.apply_custom_loan_view(db, loan_base, current_admin)
        menus = set(get_effective_menus_for_role(db, current_admin.role))
        no_contacts = "/admin/contacts" not in menus
        no_careers = not menus & {"/admin/career-applications", "/admin/ats"}

    total_contacts = 0 if (branch_scoped or no_contacts) else (db.query(func.count(ContactMessage.id)).scalar() or 0)
    total_loans = loan_base.with_entities(func.count(LoanApplication.id)).scalar() or 0
    total_careers = 0 if (branch_scoped or no_careers) else (db.query(func.count(CareerApplication.id)).scalar() or 0)

    loan_status_rows = (
        loan_base.with_entities(LoanApplication.status, func.count(LoanApplication.id))
        .group_by(LoanApplication.status)
        .all()
    )
    loan_by_status = {status_.value: count for status_, count in loan_status_rows}
    for s in LoanApplicationStatus:
        loan_by_status.setdefault(s.value, 0)

    if branch_scoped or no_careers:
        career_by_status: dict[str, int] = {s.value: 0 for s in CareerApplicationStatus}
    else:
        career_status_rows = (
            db.query(CareerApplication.status, func.count(CareerApplication.id))
            .group_by(CareerApplication.status)
            .all()
        )
        career_by_status = {status_.value: count for status_, count in career_status_rows}
        for s in CareerApplicationStatus:
            career_by_status.setdefault(s.value, 0)

    product_rows = (
        loan_base.with_entities(
            LoanApplication.product_slug,
            LoanApplication.product_name,
            func.count(LoanApplication.id),
            func.sum(LoanApplication.amount),
        )
        .group_by(LoanApplication.product_slug, LoanApplication.product_name)
        .all()
    )
    by_product = [
        ProductBreakdown(
            product_slug=slug,
            product_name=name,
            count=count,
            total_amount_requested=float(total or 0),
        )
        for slug, name, count, total in product_rows
    ]

    contacts_recent = (
        0
        if (branch_scoped or no_contacts)
        else (db.query(func.count(ContactMessage.id)).filter(ContactMessage.created_at >= seven_days_ago).scalar() or 0)
    )
    loans_recent = (
        loan_base.with_entities(func.count(LoanApplication.id))
        .filter(LoanApplication.created_at >= seven_days_ago)
        .scalar()
        or 0
    )
    careers_recent = (
        0
        if (branch_scoped or no_careers)
        else (db.query(func.count(CareerApplication.id)).filter(CareerApplication.created_at >= seven_days_ago).scalar() or 0)
    )

    total_amount = loan_base.with_entities(func.sum(LoanApplication.amount)).scalar() or 0

    return DashboardStats(
        total_contacts=total_contacts,
        total_loan_applications=total_loans,
        total_career_applications=total_careers,
        loan_applications_by_status=loan_by_status,
        career_applications_by_status=career_by_status,
        loan_applications_by_product=by_product,
        contacts_last_7_days=contacts_recent,
        loan_applications_last_7_days=loans_recent,
        career_applications_last_7_days=careers_recent,
        total_amount_requested_all_time=float(total_amount),
    )


@router.get(
    "/contacts",
    dependencies=[Depends(require_menu_access("/admin/contacts"))], response_model=PaginatedContacts)
def list_contacts(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    subject: str | None = None,
    db: Session = Depends(get_db),
) -> PaginatedContacts:
    query = db.query(ContactMessage)
    if subject:
        query = query.filter(ContactMessage.subject == subject)
    total = query.count()
    items = (
        query.order_by(ContactMessage.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return PaginatedContacts(
        meta=_page_meta(page, page_size, total),
        items=[ContactRead.model_validate(i) for i in items],
    )


@router.patch(
    "/contacts/{message_id}/handled",
    response_model=ContactRead,
    dependencies=[Depends(require_menu_access("/admin/contacts"))],
)
def set_contact_handled(
    message_id: str,
    payload: ContactHandledUpdate,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> ContactRead:
    """Marks a contact message as dealt with (or puts it back). Closes / reopens its "Reply to ..." task."""
    record = db.query(ContactMessage).filter(ContactMessage.id == message_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found.")
    if payload.handled:
        if record.handled_at is None:
            record.handled_at = datetime.now(timezone.utc)
            record.handled_by_id = current_admin.id
    else:
        record.handled_at = None
        record.handled_by_id = None
    db.commit()
    db.refresh(record)
    sync_contact_message(db, record)
    db.refresh(record)
    return ContactRead.model_validate(record)


@router.get(
    "/loan-applications",
    response_model=PaginatedLoanApplications,
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def list_loan_applications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    all_rows: bool = Query(False, alias="all"),
    status_filter: str | None = Query(None, alias="status"),
    product_slug: str | None = None,
    branch_id: str | None = Query(None, description='Only this branch\'s applications; "none" = no branch assigned.'),
    assignee_id: str | None = Query(None, description='Only this person\'s applications: an agent/officer (assigned to them) or a branch office admin (their branches); "none" = no officer assigned.'),
    sort: Literal["newest", "oldest", "branch", "amount_high", "amount_low", "name", "product", "status"] = Query(
        "newest",
        description="newest/oldest by date; branch = grouped by branch A-Z; amount_high/amount_low; name = applicant A-Z; "
        "product = product A-Z; status = workflow order (pending first). Ties always fall back to newest first.",
    ),
    q: str | None = Query(None, max_length=100, description="Free-text search: name, phone, email, ID number, location, county, product."),
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> PaginatedLoanApplications:
    """
    What a role sees here differs, since this same page/endpoint serves
    three different jobs (see app/services/role_permissions.py's comment
    on the "branch_office_admin" menu entry):
    - admin: every application, unrestricted - unchanged from before.
    - branch_office_admin: only applications routed to one of their
      managed_branch_ids - their inbox to triage and assign to officers.
    - loan_officer: only applications already assigned specifically to
      them - this is a real, intentional behavior change from before,
      when a loan_officer saw every application with no scoping at all
      (there was no assignment concept yet to scope by).
    - check_off_agent / logbook_agent / rental_loan_agent / sme_loan_agent
      / mobile_loan_agent: same as loan_officer - only applications
      routed directly to them via the "Loan Routing" admin page (see
      app/services/product_routing.py).
    Any other role reaching here (shouldn't be possible given the menu
    gate above, but defaults matter) sees nothing, not everything.
    """
    query = db.query(LoanApplication)
    if current_admin.role == "branch_office_admin":
        query = query.filter(LoanApplication.assigned_branch_id.in_(current_admin.managed_branch_ids or []))
    elif current_admin.role in AGENT_ROLES:
        query = query.filter(LoanApplication.assigned_loan_officer_id == current_admin.id)
    elif current_admin.role != "admin":
        # A custom role sees what its "loan view" setting allows (default: nothing); any other role sees nothing, not everything.
        query = access_roles.apply_custom_loan_view(db, query, current_admin)

    if status_filter:
        query = query.filter(LoanApplication.status == status_filter)
    if product_slug:
        query = query.filter(LoanApplication.product_slug == product_slug)
    query = apply_loan_search(query, q)
    query = apply_branch_filter(query, branch_id)
    query = apply_assignee_filter(db, query, assignee_id)
    total = query.count()
    newest_first = (LoanApplication.created_at.desc(), LoanApplication.id)  # tie-breaker keeps paging stable
    if sort == "branch":
        ordered = query.outerjoin(Branch, Branch.id == LoanApplication.assigned_branch_id).order_by(
            Branch.name.is_(None), Branch.name.asc(), *newest_first  # unassigned last
        )
    elif sort == "oldest":
        ordered = query.order_by(LoanApplication.created_at.asc(), LoanApplication.id)
    elif sort == "amount_high":
        ordered = query.order_by(LoanApplication.amount.desc(), *newest_first)
    elif sort == "amount_low":
        ordered = query.order_by(LoanApplication.amount.asc(), *newest_first)
    elif sort == "name":
        ordered = query.order_by(func.lower(LoanApplication.full_name).asc(), *newest_first)
    elif sort == "product":
        ordered = query.order_by(LoanApplication.product_name.asc(), *newest_first)
    elif sort == "status":
        # Explicit workflow order - alphabetical (or the DB's enum order) would differ between SQLite and Postgres.
        workflow = ["pending", "assigned", "in_progress", "contacted", "approved", "declined", "withdrawn"]
        rank = case({name: i for i, name in enumerate(workflow)}, value=LoanApplication.status, else_=len(workflow))
        ordered = query.order_by(rank, *newest_first)
    else:
        ordered = query.order_by(*newest_first)
    if all_rows:
        # ?all=true returns every matching application in one response (the
        # admin Loan Applications page uses this). Same role scoping and
        # filters as above; only the paging is skipped.
        items = ordered.all()
        page, page_size = 1, max(total, 1)
    else:
        items = ordered.offset((page - 1) * page_size).limit(page_size).all()
    return PaginatedLoanApplications(
        meta=_page_meta(page, page_size, total),
        items=to_loan_application_list_items(db, items),
    )


def _assert_can_touch_application(record: LoanApplication, current_admin: AdminUser, db: Session | None = None) -> None:
    """Shared guard for the status-update and assign endpoints below."""
    if current_admin.role == "admin":
        return
    if current_admin.role == "branch_office_admin":
        if record.assigned_branch_id and record.assigned_branch_id in (current_admin.managed_branch_ids or []):
            return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This application isn't in one of your managed branches.")
    if current_admin.role in AGENT_ROLES:
        if record.assigned_loan_officer_id == current_admin.id:
            return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This application isn't assigned to you.")
    # A custom role that was given "Work on loan applications" may act on the applications inside its loan view.
    if db is not None and access_roles.can_work_application(db, current_admin, record):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted.")


@router.patch(
    "/loan-applications/{application_id}",
    response_model=LoanApplicationRead,
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def update_loan_application_status(
    application_id: str,
    payload: StatusUpdate,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> LoanApplicationRead:
    record = db.query(LoanApplication).filter(LoanApplication.id == application_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan application not found.")
    _assert_can_touch_application(record, current_admin, db)

    valid_values = {s.value for s in LoanApplicationStatus}
    if payload.status not in valid_values:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Status must be one of: {', '.join(sorted(valid_values))}",
        )

    record.status = LoanApplicationStatus(payload.status)
    db.commit()
    db.refresh(record)
    sync_loan_application(db, record)  # ticks the officer's task off / updates it; never raises
    return to_loan_application_read(db, record)


def _get_application_for_notes(db: Session, application_id: str, current_admin: AdminUser) -> LoanApplication:
    """Loads the application and applies the same access rule as status changes: you can read/write
    notes on exactly the applications you're allowed to work on."""
    record = db.query(LoanApplication).filter(LoanApplication.id == application_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan application not found.")
    _assert_can_touch_application(record, current_admin, db)
    return record


@router.get(
    "/loan-applications/{application_id}/notes",
    response_model=list[LoanApplicationNoteRead],
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def list_loan_application_notes(
    application_id: str,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> list[LoanApplicationNoteRead]:
    """Internal staff notes on one application, newest first."""
    _get_application_for_notes(db, application_id, current_admin)
    notes = (
        db.query(LoanApplicationNote)
        .filter(LoanApplicationNote.loan_application_id == application_id)
        .order_by(LoanApplicationNote.created_at.desc())
        .all()
    )
    return [LoanApplicationNoteRead.model_validate(n) for n in notes]


@router.post(
    "/loan-applications/{application_id}/notes",
    response_model=LoanApplicationNoteRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def add_loan_application_note(
    application_id: str,
    payload: LoanApplicationNoteCreate,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> LoanApplicationNoteRead:
    """Adds a note, stamped with who wrote it and when. Notes can't be edited - add a new one to correct or follow up."""
    _get_application_for_notes(db, application_id, current_admin)
    note = LoanApplicationNote(
        loan_application_id=application_id,
        body=payload.body,
        author_id=current_admin.id,
        author_name=current_admin.username,
        author_role=current_admin.role,
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return LoanApplicationNoteRead.model_validate(note)


@router.delete(
    "/loan-applications/{application_id}/notes/{note_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def delete_loan_application_note(
    application_id: str,
    note_id: str,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> Response:
    """Only the note's author, or an admin, can remove it (e.g. something typed on the wrong application)."""
    _get_application_for_notes(db, application_id, current_admin)
    note = (
        db.query(LoanApplicationNote)
        .filter(LoanApplicationNote.id == note_id, LoanApplicationNote.loan_application_id == application_id)
        .first()
    )
    if note is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found.")
    if current_admin.role != "admin" and note.author_id != current_admin.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own notes.")
    db.delete(note)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/loan-applications/{application_id}/assign",
    response_model=LoanApplicationRead,
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def assign_loan_application(
    application_id: str,
    payload: LoanApplicationAssignRequest,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> LoanApplicationRead:
    """
    Reassigns a loan application's branch and/or hands it to a specific
    loan officer. Only admin and branch_office_admin can call this -
    loan_officer accounts receive assignments, they don't make them.
    A branch_office_admin can move an application out of a branch they manage into ANY branch;
    the receiving branch is notified.
    """
    if current_admin.role not in ("admin", "branch_office_admin") and not access_roles.has_ability(db, current_admin, "loans.manage"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted.")

    record = db.query(LoanApplication).filter(LoanApplication.id == application_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan application not found.")
    _assert_can_touch_application(record, current_admin, db)

    rerouted_to: Branch | None = None
    rerouted_from_name: str | None = None
    if payload.assigned_branch_id is not None:
        branch = db.query(Branch).filter(Branch.id == payload.assigned_branch_id).first()
        if branch is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="branch_id doesn't match a real branch.")
        # A branch office admin may send an application they manage OUT to any branch (the automatic
        # routing can pick the wrong one). They still can't pull in applications from branches they
        # don't manage - _assert_can_touch_application above requires the application to be in one of theirs.
        if branch.id != record.assigned_branch_id:
            rerouted_to = branch
            if record.assigned_branch_id:
                old_branch = db.query(Branch).filter(Branch.id == record.assigned_branch_id).first()
                rerouted_from_name = old_branch.name if old_branch else None
        record.assigned_branch_id = branch.id
        record.branch_assignment_method = "manual"
        # Reassigning branch clears any existing officer assignment - an
        # officer at the old branch isn't a valid assignee at the new one,
        # and silently leaving it set would be a worse bug than requiring
        # a fresh assignment.
        record.assigned_loan_officer_id = None
        # ...and if that leaves "assigned" pointing at nobody, revert to
        # "pending" - only from "assigned" specifically, so a status staff
        # already moved further (contacted/approved/declined) is never
        # touched by a branch change.
        if record.status == LoanApplicationStatus.assigned:
            record.status = LoanApplicationStatus.pending

    officer: AdminUser | None = None
    if payload.assigned_loan_officer_id is not None:
        # loan_officer accounts are tied to one home branch, so they can
        # only be manually assigned an application that's already routed
        # to that same branch (checked below). The per-product agent
        # roles (see AGENT_ROLES above) aren't branch-tied at all -
        # they're the individual-person routing targets configured on
        # the "Loan Routing" admin page (see app/services/product_routing.py) -
        # so that branch check doesn't apply to them.
        officer = db.query(AdminUser).filter(
            AdminUser.id == payload.assigned_loan_officer_id, AdminUser.role.in_(AGENT_ROLES)
        ).first()
        if officer is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No loan officer with that id.")
        if officer.role == "loan_officer" and officer.branch_id != record.assigned_branch_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That loan officer isn't based at this application's assigned branch.",
            )
        record.assigned_loan_officer_id = officer.id
        # Only auto-promote from "pending" specifically - if staff already
        # moved it to contacted/approved/declined, a (re)assignment
        # shouldn't silently regress that progress back to "assigned".
        if record.status == LoanApplicationStatus.pending:
            record.status = LoanApplicationStatus.assigned

    db.commit()
    db.refresh(record)
    sync_loan_application(db, record)  # moves the "Contact ..." task to the new officer; never raises

    # Fires on every manual (re)assignment made through this endpoint -
    # see notify_officer_of_manual_assignment's own docstring for why
    # this always happens after the commit above, same ordering as
    # notify_branch_of_new_application/notify_routed_admin_of_new_application
    # in app/routers/loan_applications.py. Never raises, so a
    # notification failure (or SMTP not being configured) never turns a
    # successful assignment into a failed request.
    if officer is not None:
        notify_officer_of_manual_assignment(db, officer=officer, application=record, assigned_by=current_admin)

    # Tell the receiving branch an application was moved to it. Only when the branch really changed.
    if rerouted_to is not None:
        notify_branch_of_rerouted_application(
            db,
            branch_id=rerouted_to.id,
            branch_name=rerouted_to.name,
            from_branch_name=rerouted_from_name,
            application=record,
            moved_by=current_admin,
        )

    return to_loan_application_read(db, record)


@router.get(
    "/loan-applications/branch-officers",
    response_model=list[AdminUserRead],
    dependencies=[Depends(require_menu_access("/admin/loan-applications"))],
)
def list_branch_loan_officers(
    branch_id: str | None = None,
    include_branch_admins: bool = False,  # also list the branch office admins (for the Loan Applications "assignee" filter)
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> list[AdminUserRead]:
    """
    Populates the "Loan Officer" assignment dropdown on the Loan
    Applications page. Two things changed here from the original
    "loan_officer at this branch only" version:

    1. Every agent role, not just loan_officer, is now eligible -
       AGENT_ROLES (see top of this file) also covers check_off_agent /
       logbook_agent / rental_loan_agent / sme_loan_agent /
       mobile_loan_agent, the per-product routing roles added later. A
       loan can legitimately be handled by any of these, not only a
       branch-tied loan_officer.
    2. For "admin" (unrestricted) callers, branch_id is no longer used to
       filter the result at all - it's still required as a query param
       (existing callers keep sending the row's branch as before, and
       branch_office_admin's scoping below still needs it), but for
       "admin" every active agent, at any branch or none, is returned.
       This matters because the product-agent roles above are typically
       assigned per-product rather than per-branch (see
       app/models/product_routing.py) - most have branch_id = NULL and
       would never appear in a branch-filtered list - and because an
       admin manually backfilling assignment on applications submitted
       before this routing existed needs to be able to pick ANY agent,
       not just ones who happen to share that one application's branch.
       branch_office_admin keeps the narrower, branch-scoped view: their
       role is inherently about one branch's inbox, not the whole roster.
    """
    managed = current_admin.managed_branch_ids or []
    if current_admin.role == "branch_office_admin" and branch_id and branch_id not in managed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't manage that branch.")
    if current_admin.role not in ("admin", "branch_office_admin") and not access_roles.has_ability(db, current_admin, "loans.manage"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted.")

    roles_wanted = [*AGENT_ROLES, "branch_office_admin"] if include_branch_admins and current_admin.role != "branch_office_admin" else list(AGENT_ROLES)
    query = db.query(AdminUser).filter(AdminUser.role.in_(roles_wanted), AdminUser.is_active.is_(True))
    if current_admin.role == "branch_office_admin":
        # branch_id omitted -> every officer across all the branches this admin manages
        # (the Loan Applications page loads this once, alongside the applications, and
        # filters per row by officer.branch_id).
        query = query.filter(AdminUser.branch_id == branch_id) if branch_id else query.filter(AdminUser.branch_id.in_(managed))
    officers = query.order_by(AdminUser.role.asc(), AdminUser.username.asc()).all()
    full_names = _profile_full_names(db)
    result = []
    for o in officers:
        item = AdminUserRead.model_validate(o)
        item.full_name = full_names.get(o.id)
        result.append(item)
    return result


@router.get(
    "/career-applications",
    dependencies=[Depends(require_any_menu("/admin/career-applications", "/admin/ats"))], response_model=PaginatedCareerApplications)
def list_career_applications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: str | None = Query(None, alias="status"),
    job_id: str | None = None,
    q: str | None = Query(None, description="Free-text search across name, email, and phone."),
    db: Session = Depends(get_db),
) -> PaginatedCareerApplications:
    query = db.query(CareerApplication)
    if status_filter:
        query = query.filter(CareerApplication.status == status_filter)
    if job_id:
        query = query.filter(CareerApplication.job_id == job_id)
    if q:
        # Same "one box, several fields" search as the ATS screening list
        # (admin_ats_screening.py) - OR across name/email/phone so any of
        # the three matches, not all three at once.
        term = f"%{q.strip()}%"
        query = query.filter(
            or_(
                CareerApplication.full_name.ilike(term),
                CareerApplication.email.ilike(term),
                CareerApplication.phone.ilike(term),
            )
        )
    total = query.count()
    items = (
        query.order_by(CareerApplication.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return PaginatedCareerApplications(
        meta=_page_meta(page, page_size, total),
        items=[CareerApplicationRead.model_validate(i) for i in items],
    )


@router.patch(
    "/career-applications/{application_id}",
    dependencies=[Depends(require_any_menu("/admin/career-applications", "/admin/ats"))], response_model=CareerApplicationRead)
def update_career_application_status(
    application_id: str, payload: StatusUpdate, db: Session = Depends(get_db)
) -> CareerApplicationRead:
    record = db.query(CareerApplication).filter(CareerApplication.id == application_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Career application not found.")

    valid_values = {s.value for s in CareerApplicationStatus}
    if payload.status not in valid_values:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Status must be one of: {', '.join(sorted(valid_values))}",
        )

    previous_status = record.status
    record.status = CareerApplicationStatus(payload.status)
    db.commit()
    db.refresh(record)
    sync_career_application(db, record)  # never raises

    if record.status != previous_status:
        # Never allowed to fail this request - see maybe_auto_notify's docstring.
        maybe_auto_notify(db, record, record.status.value)

    return CareerApplicationRead.model_validate(record)


@router.delete(
    "/career-applications/{application_id}",
    dependencies=[Depends(require_menu_access("/admin/career-applications"))], status_code=status.HTTP_204_NO_CONTENT)
def delete_career_application(application_id: str, db: Session = Depends(get_db)) -> None:
    """
    Hard delete, including everything that references this application by
    FK - none of these have a DB-level ON DELETE CASCADE (see the ats.py
    and notification.py model docstrings), so each dependent table is
    cleared explicitly before the application row itself, same pattern as
    delete_job's ATSConfiguration cleanup above:
      - ats_screening_results (one row, unique per application)
      - ats_recruiter_notes   (zero or more)
      - ats_audit_log         (zero or more - the append-only ATS trail)
      - notification_logs     (zero or more - candidate email history)
    The CV in Supabase Storage is also removed, but that step is
    best-effort: a storage hiccup shouldn't leave admins unable to delete
    a record that's otherwise gone from the database.
    """
    record = db.query(CareerApplication).filter(CareerApplication.id == application_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Career application not found.")

    db.query(ATSAuditLog).filter(ATSAuditLog.application_id == application_id).delete()
    db.query(ATSRecruiterNote).filter(ATSRecruiterNote.application_id == application_id).delete()
    db.query(ATSScreeningResult).filter(ATSScreeningResult.application_id == application_id).delete()
    db.query(NotificationLog).filter(NotificationLog.application_id == application_id).delete()
    db.flush()  # avoid FK constraint violations when the application row itself is deleted

    try:
        supabase.storage.from_(BUCKET).remove([record.cv_stored_filename])
    except Exception:
        logger.exception("Failed to remove CV from Supabase Storage: %s", record.cv_stored_filename)

    db.delete(record)
    db.commit()

    drop_tasks_for(db, "career_review", application_id)
    logger.info("Admin deleted career application %s and its dependent records", application_id)


@router.delete(
    "/loan-applications/{application_id}",
    dependencies=[Depends(access_roles.require_ability("loans.delete", menu="/admin/loan-applications"))],
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_loan_application(
    application_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> None:
    """
    Permanently removes a loan application (administrators only), for test or spam submissions and records that must not be kept.
    Also removes what hangs off it: its notes, the in-app notifications about it, and the automatic tasks that follow it.
    The Audit Trail keeps a line saying who deleted whose application (name and product, never the contents).
    """
    record = db.query(LoanApplication).filter(LoanApplication.id == application_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan application not found.")
    if not access_roles.can_see_application(db, current_admin, record):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This application isn't in your loan view.")
    who = f"{record.full_name} ({getattr(record, 'product_name', '') or 'loan application'})"

    db.query(LoanApplicationNote).filter(LoanApplicationNote.loan_application_id == application_id).delete(synchronize_session=False)
    db.query(InternalNotification).filter(InternalNotification.related_loan_application_id == application_id).delete(synchronize_session=False)
    db.delete(record)
    db.commit()

    from app.services.auto_tasks import LOAN_ASSIGN, LOAN_CONTACT, drop_tasks_for

    drop_tasks_for(db, LOAN_CONTACT, application_id)
    drop_tasks_for(db, LOAN_ASSIGN, application_id)
    audit_trail.log_event(db, request, action="delete", area="loan-applications", actor=current_admin, entity_id=application_id,
                          summary=f"Permanently deleted loan application: {who}", status_code=204)


@router.delete(
    "/contacts/{message_id}",
    dependencies=[Depends(access_roles.require_ability("contacts.delete", menu="/admin/contacts"))],
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_contact_message(
    message_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> None:
    """Permanently removes a contact message (administrators only) and the automatic "reply" task that follows it."""
    record = db.query(ContactMessage).filter(ContactMessage.id == message_id).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact message not found.")
    who = f"{record.name} <{record.email}>"
    db.delete(record)
    db.commit()

    from app.services.auto_tasks import CONTACT_REPLY, drop_tasks_for

    drop_tasks_for(db, CONTACT_REPLY, message_id)
    audit_trail.log_event(db, request, action="delete", area="contacts", actor=current_admin, entity_id=message_id,
                          summary=f"Permanently deleted contact message from {who}", status_code=204)


# @router.get("/career-applications/{application_id}/cv")
# def download_career_application_cv(application_id: str, db: Session = Depends(get_db)) -> FileResponse:
#     record = db.query(CareerApplication).filter(CareerApplication.id == application_id).first()
#     if record is None:
#         raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Career application not found.")

#     file_path: Path = settings.upload_dir / "careers" / record.cv_stored_filename
#     if not file_path.exists():
#         raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CV file not found on disk.")

#     return FileResponse(
#         path=file_path,
#         filename=record.cv_original_filename,
#         media_type="application/pdf",
#     )
@router.get(
    "/career-applications/{application_id}/cv",
    dependencies=[Depends(require_any_menu("/admin/career-applications", "/admin/ats"))],)
def download_career_application_cv(
    application_id: str,
    db: Session = Depends(get_db),
):
    record = (
        db.query(CareerApplication)
        .filter(CareerApplication.id == application_id)
        .first()
    )

    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Career application not found.",
        )

    try:
        file_data = (
            supabase.storage
            .from_(BUCKET)
            .download(record.cv_stored_filename)
        )
    except Exception:
        logger.exception(
            "Failed to download CV from Supabase Storage: %s",
            record.cv_stored_filename,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="CV file not found in storage.",
        )

    return Response(
        content=file_data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{record.cv_original_filename}"'
            )
        },
    )


# ---------------------------------------------------------------------------
# Admin user management - lets a logged-in admin create additional admin
# accounts from the dashboard, instead of every admin sharing one set of
# env-var credentials.
# ---------------------------------------------------------------------------


def _resolve_new_user_role(db: Session, payload: AdminUserCreate) -> tuple[str, str | None]:
    """
    The access role for a new login, and the job role (if any) for its staff profile.
    An explicit role wins. With none given: the job role's default access role if it has one, else "admin" exactly as before
    (but a job role WITHOUT a default is an error: nobody is silently made an administrator because a job role was picked).
    """
    job_role_id: str | None = None
    suggested: str | None = None
    if payload.performance_role_id:
        if not get_settings().performance_module_enabled:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Job roles need the Staff Performance module.")
        from app.models.performance import PerformanceRole

        job = db.get(PerformanceRole, payload.performance_role_id)
        if job is None or not job.is_active:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That job role doesn't exist or is switched off.")
        job_role_id, suggested = job.id, job.default_access_role

    role = payload.role
    if role is None:
        if payload.performance_role_id and not (suggested and access_roles.is_known_role(db, suggested)):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="This job role has no default access role. Choose a role for the login.")
        role = suggested or "admin"
    if not access_roles.is_known_role(db, role):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f'"{role}" is not a valid role.')
    return role, job_role_id


def _profile_full_names(db: Session) -> dict[str, str]:
    """admin user id -> full name from their staff profile (only people who have one). Never raises: names are a nicety."""
    names: dict[str, str] = {}
    try:
        from app.models.performance import StaffProfile

        for uid, full in db.query(StaffProfile.admin_user_id, StaffProfile.full_name).filter(StaffProfile.admin_user_id.isnot(None)).all():
            if full and full.strip():
                names[uid] = full.strip()
    except Exception:
        return {}
    return names


@router.get("/users", response_model=AdminUserListResponse, dependencies=[Depends(require_roles("admin"))])
def list_admin_users(db: Session = Depends(get_db)) -> AdminUserListResponse:
    users = db.query(AdminUser).order_by(AdminUser.created_at.asc()).all()
    labels = {item["key"]: item["label"] for item in access_roles.role_catalog(db)}
    job_by_user: dict[str, tuple[str, str | None]] = {}
    if get_settings().performance_module_enabled:
        # Which job role each login has, and which access role that job role suggests (shown so a mismatch is easy to spot).
        from app.models.performance import PerformanceRole, StaffProfile

        rows = (
            db.query(StaffProfile.admin_user_id, PerformanceRole.name, PerformanceRole.default_access_role)
            .join(PerformanceRole, PerformanceRole.id == StaffProfile.performance_role_id)
            .filter(StaffProfile.admin_user_id.isnot(None))
            .all()
        )
        job_by_user = {uid: (name, suggested) for uid, name, suggested in rows}
    full_names = _profile_full_names(db)
    items = []
    for u in users:
        item = AdminUserRead.model_validate(u)
        item.full_name = full_names.get(u.id)
        item.role_label = labels.get(u.role, u.role)
        job = job_by_user.get(u.id)
        if job is not None:
            item.job_role_name = job[0]
            if job[1] and job[1] in labels:
                item.suggested_role, item.suggested_role_label = job[1], labels[job[1]]
        items.append(item)
    return AdminUserListResponse(items=items)


@router.post(
    "/users",
    response_model=AdminUserCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_roles("admin"))],
)
def create_admin_user(
    payload: AdminUserCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> AdminUserCreateResponse:
    existing = db.query(AdminUser).filter(AdminUser.username == payload.username).first()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'An admin with username "{payload.username}" already exists.',
        )

    if payload.branch_id is not None and not db.query(Branch).filter(Branch.id == payload.branch_id).first():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="branch_id doesn't match a real branch.")
    if payload.managed_branch_ids:
        found = {b.id for b in db.query(Branch).filter(Branch.id.in_(payload.managed_branch_ids)).all()}
        missing = set(payload.managed_branch_ids) - found
        if missing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown branch id(s): {', '.join(missing)}")

    role, job_role_id = _resolve_new_user_role(db, payload)

    user = AdminUser(
        username=payload.username,
        password_hash=hash_password(payload.password),
        role=role,
        email=payload.email,
        branch_id=payload.branch_id,
        managed_branch_ids=payload.managed_branch_ids,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    if get_settings().performance_module_enabled:
        # Every login is also a staff member. Never lets a performance problem undo a login that was created.
        try:
            from app.services.performance_sync import ensure_profile

            ensure_profile(db, user, full_name=payload.full_name, actor=current_admin.username, performance_role_id=job_role_id)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("Could not create the staff profile for %r; it will be created at the next start.", user.username)

    logger.info(
        "Admin user %r created a new %s account: %r", current_admin.username, user.role, user.username
    )
    audit_trail.log_event(db, request, action="create", area="users", actor=current_admin, entity_id=user.id,
                          summary=f"Created login {user.username!r} with role {user.role}", status_code=201,
                          details={"username": user.username, "role": user.role})

    return AdminUserCreateResponse(data=AdminUserRead.model_validate(user))


@router.delete("/users/{user_id}", response_model=AdminUserRead, dependencies=[Depends(require_roles("admin"))])
def deactivate_admin_user(
    user_id: str,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> AdminUserRead:
    """
    Soft-deletes (deactivates) an admin account rather than hard-deleting it,
    preserving an audit trail of who created what. Guards against locking
    everyone out: you can't deactivate yourself, and you can't deactivate
    the last remaining active admin.
    """
    user = db.query(AdminUser).filter(AdminUser.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Admin user not found.")

    _guard_deactivation(user, current_admin, db)

    user.is_active = False
    db.commit()
    db.refresh(user)
    return AdminUserRead.model_validate(user)


@router.delete(
    "/users/{user_id}/permanent",
    response_model=AdminUserHardDeleteResponse,
    dependencies=[Depends(require_roles("admin"))],
)
def delete_admin_user_permanently(
    user_id: str,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> AdminUserHardDeleteResponse:
    """
    Permanently removes an admin account - unlike DELETE /users/{id}
    above (which only deactivates, keeping the row and its history),
    this actually deletes the row. Several other tables reference
    admin_users.id by foreign key, so deleting the row outright without
    first resolving those references would fail with a foreign-key
    constraint error - this walks every one of them first, in the same
    transaction as the delete itself (so if anything here fails, nothing
    commits and the admin account is left untouched):
 
    - Content whose only real owner was this admin - their ATS
      recruiter notes on candidates, and any internal notifications
      addressed specifically to them - is deleted along with the
      account, since it has no meaning without them.
    - Everything else that merely records this admin as the one who did
      or was assigned something (loan application officer assignments,
      product routing assignments, ATS audit log entries, batch
      screening jobs, screening-recommendation overrides, notification
      logs) keeps existing exactly as it was, just with that reference
      cleared to null - the history and the work product both survive;
      only the "who" part of "who did this" is lost, same as it would be
      for any admin who's simply no longer around to ask. Note that a
      notification log's sent_by_admin_id already uses null to mean
      "sent automatically by the system" - after this, a notification
      this admin sent manually looks the same as one sent by automation;
      there's no separate "sent by a since-deleted admin" state.
 
    Guarded the same way as deactivation (see _guard_deactivation): you
    can't delete your own account this way, and the last remaining
    active admin can't be deleted by anyone - both to avoid ever locking
    every admin out of the dashboard.
    """
    user = db.query(AdminUser).filter(AdminUser.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Admin user not found.")
    
    _guard_deactivation(user, current_admin, db, action="permanently delete")
 
    # Owned content with no meaning once this admin is gone - deleted
    # outright rather than left behind with a null owner.
    deleted_notes = db.query(ATSRecruiterNote).filter(ATSRecruiterNote.admin_id == user_id).delete(
        synchronize_session=False
    )
    deleted_notifications = (
        db.query(InternalNotification)
        .filter(InternalNotification.recipient_admin_id == user_id)
        .delete(synchronize_session=False)
    )
 
    # Everything else: the record/assignment/log entry stays, only the
    # reference to this admin is cleared, so the delete below can't hit a
    # foreign-key conflict from any of these tables.
    unassigned_loans = (
        db.query(LoanApplication)
        .filter(LoanApplication.assigned_loan_officer_id == user_id)
        .update({LoanApplication.assigned_loan_officer_id: None}, synchronize_session=False)
    )
    db.query(ProductRoutingAgent).filter(ProductRoutingAgent.admin_id == user_id).delete(synchronize_session=False)
    db.query(TrainingAcknowledgment).filter(TrainingAcknowledgment.admin_id == user_id).delete(synchronize_session=False)
    db.query(TrainingMaterial).filter(TrainingMaterial.created_by_id == user_id).update({TrainingMaterial.created_by_id: None}, synchronize_session=False)
    # Tasks stay (an admin still needs to see the work); they just lose the reference to this person.
    db.query(Task).filter(Task.assigned_to_id == user_id).update({Task.assigned_to_id: None}, synchronize_session=False)
    db.query(Task).filter(Task.created_by_id == user_id).update({Task.created_by_id: None}, synchronize_session=False)
    db.query(TaskUpdate).filter(TaskUpdate.author_id == user_id).update({TaskUpdate.author_id: None}, synchronize_session=False)
    anonymized = 0
    anonymized += (
        db.query(ProductRoutingAssignment)
        .filter(ProductRoutingAssignment.assigned_admin_id == user_id)
        .update({ProductRoutingAssignment.assigned_admin_id: None}, synchronize_session=False)
    )
    anonymized += (
        db.query(ATSScreeningResult)
        .filter(ATSScreeningResult.override_by == user_id)
        .update({ATSScreeningResult.override_by: None}, synchronize_session=False)
    )
    anonymized += (
        db.query(ATSAuditLog)
        .filter(ATSAuditLog.admin_id == user_id)
        .update({ATSAuditLog.admin_id: None}, synchronize_session=False)
    )
    anonymized += (
        db.query(ATSBatchJob)
        .filter(ATSBatchJob.admin_id == user_id)
        .update({ATSBatchJob.admin_id: None}, synchronize_session=False)
    )
    anonymized += (
        db.query(NotificationLog)
        .filter(NotificationLog.sent_by_admin_id == user_id)
        .update({NotificationLog.sent_by_admin_id: None}, synchronize_session=False)
    )
 
    deleted_username = user.username
    db.delete(user)
    db.commit()
 
    logger.info(
        "Admin user %r permanently deleted account %r (notes=%d, notifications=%d, unassigned_loans=%d, anonymized=%d)",
        current_admin.username,
        deleted_username,
        deleted_notes,
        deleted_notifications,
        unassigned_loans,
        anonymized,
    )
 
    return AdminUserHardDeleteResponse(
        deleted_recruiter_notes=deleted_notes,
        deleted_internal_notifications=deleted_notifications,
        unassigned_loan_applications=unassigned_loans,
        anonymized_records=anonymized,
    )


def _guard_deactivation(user: AdminUser, current_admin: AdminUser, db: Session, action: str = "deactivate") -> None:
    """
    Shared by DELETE /users/{id}, PATCH /users/{id} (when it sets
    is_active=False), and DELETE /users/{id}/permanent so all three paths
    enforce the same lockout prevention: you can't act on your own
    account this way, and the last remaining active admin can't be
    removed by anyone. Compares by ID, not username - usernames can
    change, IDs don't. `action` only changes the wording of the error
    message (e.g. "deactivate" vs "permanently delete") - the rule
    itself is the same either way.
    """
    if user.id == current_admin.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"You can't {action} your own account.")
 
    active_count = db.query(func.count(AdminUser.id)).filter(AdminUser.is_active.is_(True)).scalar() or 0
    if user.is_active and active_count <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Can't {action} the last remaining active admin account.",
        )


@router.patch("/users/{user_id}", response_model=AdminUserUpdateResponse, dependencies=[Depends(require_roles("admin"))])
def update_admin_user(
    user_id: str,
    payload: AdminUserUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> AdminUserUpdateResponse:
    """
    Updates one or more fields on an admin account: username, password,
    and/or is_active (so this endpoint also covers reactivating a
    previously-deactivated admin, not just editing active ones).
    Only fields actually present in the request body are changed.
    """
    user = db.query(AdminUser).filter(AdminUser.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Admin user not found.")

    before = {"username": user.username, "role": user.role, "is_active": user.is_active, "email": user.email, "branch_id": user.branch_id}

    if payload.username is not None and payload.username != user.username:
        existing = db.query(AdminUser).filter(AdminUser.username == payload.username).first()
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f'An admin with username "{payload.username}" already exists.',
            )
        user.username = payload.username
        # No session-invalidation workaround needed here - the JWT subject
        # is current_admin.id, which doesn't change when a username does.

    if payload.password is not None:
        user.password_hash = hash_password(payload.password)

    if payload.role is not None:
        if not access_roles.is_known_role(db, payload.role):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f'"{payload.role}" is not a valid role.')
        user.role = payload.role

    if payload.email is not None:
        user.email = payload.email

    if payload.branch_id is not None:
        if not db.query(Branch).filter(Branch.id == payload.branch_id).first():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="branch_id doesn't match a real branch.")
        user.branch_id = payload.branch_id

    if payload.managed_branch_ids is not None:
        found = {b.id for b in db.query(Branch).filter(Branch.id.in_(payload.managed_branch_ids)).all()}
        missing = set(payload.managed_branch_ids) - found
        if missing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown branch id(s): {', '.join(missing)}")
        user.managed_branch_ids = payload.managed_branch_ids

    if payload.is_active is not None and payload.is_active != user.is_active:
        if payload.is_active is False:
            _guard_deactivation(user, current_admin, db)
        user.is_active = payload.is_active

    db.commit()
    db.refresh(user)
    if payload.is_active is not None and get_settings().performance_module_enabled:
        try:
            from app.services.performance_sync import mirror_active

            mirror_active(db, user)
        except Exception:  # noqa: BLE001
            db.rollback()

    logger.info("Admin user %r updated account %r", current_admin.username, user.username)

    after = {"username": user.username, "role": user.role, "is_active": user.is_active, "email": user.email, "branch_id": user.branch_id}
    changes = {k: [before[k], after[k]] for k in after if before[k] != after[k]}
    if payload.password is not None:
        changes["password"] = "changed"  # never the password itself
    pieces = [f"{k}: {v[0]} -> {v[1]}" for k, v in changes.items() if isinstance(v, list) and k != "email"]
    pieces += [k for k, v in changes.items() if not isinstance(v, list)] + (["email"] if "email" in changes else [])
    audit_trail.log_event(db, request, action="update", area="users", actor=current_admin, entity_id=user.id,
                          summary=f"Changed login {user.username!r}" + (f" ({'; '.join(pieces)})" if pieces else " (no changes)"),
                          details={"changes": {k: ("<changed>" if k == "email" else v) for k, v in changes.items()}})

    return AdminUserUpdateResponse(data=AdminUserRead.model_validate(user))
