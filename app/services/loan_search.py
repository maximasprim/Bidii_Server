"""
Free-text search for the admin Loan Applications page (and its exports).

``apply_loan_search(query, q)`` narrows a LoanApplication query to rows matching ``q``:
- the text is split into words and EVERY word must match somewhere (so "grace nairobi" finds
  Grace in Nairobi), where "somewhere" = name, phone, email, ID number, location, county,
  product, plan or branch-routing text;
- phone numbers match however they were typed or stored: "0712 345 678", "+254712345678" and
  "712345678" all find the same person (spaces, dashes, brackets and a leading 0/+254 ignored);
- % and _ typed by the user are matched literally, never as wildcards.

It only adds filters, so the caller's role scoping (what this admin may see at all) still applies.
"""

import re

from sqlalchemy import and_, func, or_

from app.models.loan_application import LoanApplication

MAX_TERMS = 6  # ignore anything past this many words
MAX_LEN = 100


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _phone_core(term: str) -> str | None:
    """Digits of a phone-looking term without the country code / leading 0, or None if too short to be one."""
    digits = re.sub(r"\D", "", term)
    if digits.startswith("254"):
        digits = digits[3:]
    digits = digits.lstrip("0")
    return digits if len(digits) >= 4 else None


def _digits_only(column):
    """SQL expression: the column with spaces, dashes, brackets and + removed (works on SQLite and Postgres)."""
    expr = column
    for ch in (" ", "-", "(", ")", "+", "."):
        expr = func.replace(expr, ch, "")
    return expr


def apply_loan_search(query, q: str | None):
    if not q:
        return query
    terms = [t for t in re.split(r"\s+", q.strip()[:MAX_LEN]) if t][:MAX_TERMS]
    for term in terms:
        like = f"%{_escape_like(term)}%"
        options = [
            LoanApplication.full_name.ilike(like, escape="\\"),
            LoanApplication.email.ilike(like, escape="\\"),
            LoanApplication.id_number.ilike(like, escape="\\"),
            LoanApplication.location.ilike(like, escape="\\"),
            LoanApplication.county.ilike(like, escape="\\"),
            LoanApplication.product_name.ilike(like, escape="\\"),
            LoanApplication.tier_label.ilike(like, escape="\\"),
        ]
        core = _phone_core(term)
        if core:
            options.append(_digits_only(LoanApplication.phone).ilike(f"%{core}%"))
        else:
            options.append(LoanApplication.phone.ilike(like, escape="\\"))
        query = query.filter(or_(*options))
    return query


def apply_branch_filter(query, branch_id: str | None):
    """Narrows a LoanApplication query to one branch. The special value "none" means applications
    with no branch assigned. Only ever narrows - role scoping is applied separately by the caller,
    so passing a branch a user isn't allowed to see just returns nothing."""
    from app.models.loan_application import LoanApplication

    if not branch_id:
        return query
    if branch_id == "none":
        return query.filter(LoanApplication.assigned_branch_id.is_(None))
    return query.filter(LoanApplication.assigned_branch_id == branch_id)


def apply_assignee_filter(db, query, assignee_id: str | None):
    """Narrows a LoanApplication query to one person's work. Only ever narrows (role scoping is applied separately).
    - "none": applications with no officer/agent assigned.
    - an agent / loan officer: the applications assigned to them.
    - a branch office admin: the applications in the branches they manage (that is how their work is routed to them).
    - anyone else (or an unknown id): nothing."""
    from app.models.admin_user import AdminUser
    from app.models.loan_application import LoanApplication

    if not assignee_id:
        return query
    if assignee_id == "none":
        return query.filter(LoanApplication.assigned_loan_officer_id.is_(None))
    person = db.query(AdminUser).filter(AdminUser.id == assignee_id).first()
    if person is None:
        return query.filter(False)  # noqa: E712
    if person.role == "branch_office_admin":
        return query.filter(LoanApplication.assigned_branch_id.in_(person.managed_branch_ids or []))
    return query.filter(LoanApplication.assigned_loan_officer_id == assignee_id)
