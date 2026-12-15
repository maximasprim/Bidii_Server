"""
The audit trail: a permanent record of who did what in the admin dashboard.

* Every change made through the admin API (create / update / delete / actions) and every download or export is recorded automatically,
  by one piece of middleware - so nothing has to be remembered page by page, and new pages are covered from day one.
* Sign-ins (successful, wrong password, blocked), password resets and changes to logins (role, status, username...) are recorded with
  details by the code that handles them.
* A line says who, what area, which record, the result (ok / failed / denied), the time, address and browser. It never holds a password, a
  token or the contents of a form.
* Writing the trail can never make a request fail: any problem is logged and the request carries on.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import BackgroundTasks, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_audit_log import AdminAuditLog
from app.services.public_ratelimit import client_ip, limiter

logger = logging.getLogger("bidii.audit")

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

# Things that are not changes (reading a notification, previews, token renewal) or that are written with more detail elsewhere.
SKIP = re.compile(
    r"^/api/admin/(refresh|login|forgot-password|reset-password)$"
    r"|/read$|/read-all$|/preview$|/dry-run$|/scales/preview$|/notifications/test$"
)
# Reading these is worth a line: they hand over a lot of data (or a person's CV).
SENSITIVE_READ = re.compile(r"export|download|/cv\b|/pdf\b|/docx\b|\.xlsx|\.csv", re.IGNORECASE)

AREA_LABELS = {
    "users": "System users", "loan-applications": "Loan applications", "career-applications": "Career applications", "contacts": "Contact messages",
    "news": "News articles", "jobs": "Job listings", "notifications": "Candidate notifications", "loan-tiers": "Products", "loan-terms": "Products",
    "branches": "Branches", "role-permissions": "Roles & permissions", "access-roles": "Roles & permissions", "loan-routing": "Loan routing",
    "tasks": "Tasks", "training": "Training", "ats": "Candidate screening", "performance": "Staff performance", "auth": "Sign-in",
}
VERBS = {"POST": "Created / ran", "PUT": "Updated", "PATCH": "Updated", "DELETE": "Deleted"}
ACTIONS = {"POST": "create", "PUT": "update", "PATCH": "update", "DELETE": "delete"}


def outcome_for(status_code: int | None) -> str:
    if status_code is None or status_code < 400:
        return "ok"
    return "denied" if status_code in (401, 403) else "failed"


def _clean(value: str | None, limit: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", value or "")[:limit]


def area_of(path: str) -> str:
    parts = [p for p in path.split("/") if p]  # api, admin, <area>, ...
    return parts[2] if len(parts) > 2 else ""


def _summary(request: Request, area: str, status_code: int, download: bool) -> str:
    route = request.scope.get("route")
    template = getattr(route, "path", request.url.path)
    tail = [p for p in template.split("/")[4:] if p and not p.startswith("{")]  # static words after the area, e.g. "notes"
    label = AREA_LABELS.get(area, area.replace("-", " ").capitalize() or "Dashboard")
    what = "Downloaded / exported" if download else VERBS.get(request.method, request.method)
    text = f"{what} - {label}" + (f" ({' / '.join(tail)})" if tail else "")
    return text  # the result (done / failed / denied) is its own column, so it is not repeated here


def _open_session(app):
    """A database session the same way the app gets one (so tests that swap the database are followed too)."""
    factory = app.dependency_overrides.get(get_db, get_db)
    gen = factory()
    return next(gen), gen


def _add(db: Session, **fields: Any) -> None:
    db.add(AdminAuditLog(**fields))
    db.commit()


def log_event(
    db: Session,
    request: Request | None,
    *,
    action: str,
    area: str,
    summary: str,
    actor: Any = None,
    actor_username: str | None = None,
    entity_id: str | None = None,
    status_code: int | None = 200,
    details: dict | None = None,
) -> None:
    """A detailed line, written by the code that knows what happened. Marks the request as already recorded so the automatic line is skipped."""
    try:
        if request is not None:
            request.state.audit_logged = True
        _add(
            db,
            actor_id=getattr(actor, "id", None),
            actor_username=_clean(getattr(actor, "username", None) or actor_username or "", 100),
            actor_role=getattr(actor, "role", None),
            action=action,
            area=area,
            summary=_clean(summary, 400),
            entity_id=_clean(entity_id, 80) or None,
            method=request.method if request is not None else None,
            path=_clean(request.url.path, 300) if request is not None else None,
            status_code=status_code,
            outcome=outcome_for(status_code),
            ip=_clean(client_ip(request), 64) if request is not None else None,
            user_agent=_clean(request.headers.get("user-agent"), 200) if request is not None else None,
            details=details,
        )
    except Exception:  # noqa: BLE001 - the trail must never break the thing it records
        logger.exception("Could not write an audit trail line")
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def log_blocked_login(db: Session, request: Request, username: str) -> None:
    """A sign-in refused because of too many wrong passwords - written at most once every 5 minutes per address and username."""
    key = f"audit-blocked:{client_ip(request)}:{username.strip().lower()}"
    if limiter.wait_if_full(key, 1, 300) is None:
        limiter.hit(key, 300)
        log_event(db, request, action="login_blocked", area="auth", actor_username=username, status_code=429,
                  summary="Sign-in blocked: too many wrong passwords")


def _record_automatic(app, info: dict) -> None:
    """Runs after the response has been sent."""
    db = gen = None
    try:
        db, gen = _open_session(app)
        from app.models.admin_user import AdminUser
        from app.services.auth import decode_payload

        actor = None
        token = info["token"]
        if token:
            try:
                actor = db.get(AdminUser, decode_payload(token).get("sub"))
            except Exception:  # noqa: BLE001 - an expired or invalid token simply means "not signed in"
                actor = None
        if actor is None:
            # Someone not signed in poking an admin address: worth a line, but a flood of them must not fill the table.
            key = f"audit-anon:{info['ip']}"
            if limiter.wait_if_full(key, 20, 3600) is not None:
                return
            limiter.hit(key, 3600)
        _add(
            db,
            actor_id=actor.id if actor else None,
            actor_username=actor.username if actor else "(not signed in)",
            actor_role=actor.role if actor else None,
            action=info["action"],
            area=info["area"],
            summary=info["summary"],
            entity_id=info["entity_id"],
            method=info["method"],
            path=info["path"],
            status_code=info["status_code"],
            outcome=outcome_for(info["status_code"]),
            ip=info["ip"],
            user_agent=info["user_agent"],
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not write an audit trail line")
    finally:
        if gen is not None:
            try:
                gen.close()
            except Exception:  # noqa: BLE001
                pass


def install(app) -> None:
    """Adds the automatic recording of admin changes to the app."""

    @app.middleware("http")
    async def audit_admin_changes(request: Request, call_next):
        response = await call_next(request)
        try:
            path = request.url.path
            if not path.startswith("/api/admin/") or SKIP.search(path) or getattr(request.state, "audit_logged", False):
                return response
            download = request.method == "GET" and bool(SENSITIVE_READ.search(path)) and response.status_code < 400
            if request.method not in MUTATING and not download:
                return response
            route = request.scope.get("route")
            if route is None and response.status_code in (404, 405):
                return response  # not a real admin address: nothing was attempted
            params = request.scope.get("path_params") or {}
            area = area_of(path)
            auth = request.headers.get("authorization", "")
            info = {
                "token": auth[7:] if auth.lower().startswith("bearer ") else None,
                "ip": _clean(client_ip(request), 64),
                "action": "download" if download else ACTIONS.get(request.method, "action"),
                "area": area,
                "summary": _summary(request, area, response.status_code, download),
                "entity_id": _clean(str(next(iter(params.values()), "")), 80) or None,
                "method": request.method,
                "path": _clean(path, 300),
                "status_code": response.status_code,
                "user_agent": _clean(request.headers.get("user-agent"), 200),
            }
            tasks = BackgroundTasks()
            if response.background is not None:
                tasks.add_task(response.background)  # keep whatever the handler itself scheduled (e.g. sending an email)
            tasks.add_task(_record_automatic, app, info)
            response.background = tasks
        except Exception:  # noqa: BLE001
            logger.exception("Audit trail middleware problem")
        return response
