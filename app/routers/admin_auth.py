import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.password_reset_token import PasswordResetToken
from app.schemas.auth import (
    AdminLoginRequest,
    AdminLoginResponse,
    ForgotPasswordRequest,
    MessageResponse,
    ResetPasswordRequest,
)
from app.services.auth import _bearer_scheme, create_access_token, decode_payload, get_current_admin, hash_password, verify_password
from app.services.email_sender import EmailError, is_email_configured, send_email
from app.services.performance_ratelimit import SlidingWindowLimiter
from app.services import audit_trail
from app.services.public_ratelimit import check_login_allowed, client_ip, record_login_failure, record_login_success

logger = logging.getLogger("bidii.admin_auth")
settings = get_settings()

router = APIRouter(prefix="/api/admin", tags=["admin-auth"])


@router.post("/login", response_model=AdminLoginResponse)
def admin_login(payload: AdminLoginRequest, request: Request, db: Session = Depends(get_db)) -> AdminLoginResponse:
    """
    DB-backed admin login. The first admin user is seeded automatically on
    startup from ADMIN_USERNAME/ADMIN_PASSWORD in .env (see main.py) - after
    that, additional admins are created from the dashboard itself
    (POST /api/admin/users), not through environment variables.
    """
    # Too many wrong passwords from this address (for this username, or overall) in the last 15 minutes: refuse before doing any work.
    try:
        check_login_allowed(request, payload.username)
    except HTTPException:
        audit_trail.log_blocked_login(db, request, payload.username)
        raise

    user = db.query(AdminUser).filter(AdminUser.username == payload.username).first()

    # Always run verify_password, even when no user was found, using a dummy
    # hash - otherwise a "no such user" response returns faster than a
    # "wrong password" response, letting an attacker enumerate usernames by
    # timing alone.
    password_hash = user.password_hash if user else "$2b$12$" + "0" * 53
    password_ok = verify_password(payload.password, password_hash)

    if not user or not user.is_active or not password_ok:
        logger.warning("Failed admin login attempt for username=%r", payload.username)
        record_login_failure(request, payload.username)
        audit_trail.log_event(
            db, request, action="login_failed", area="auth", actor_username=payload.username, status_code=401,
            summary="Sign-in failed: " + ("account is switched off" if user and not user.is_active and password_ok else "wrong username or password"),
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")

    record_login_success(request, payload.username)
    audit_trail.log_event(db, request, action="login", area="auth", actor=user, summary="Signed in", entity_id=user.id)

    token = create_access_token(subject=user.id, role=user.role)
    return AdminLoginResponse(access_token=token, expires_in_minutes=settings.jwt_expiry_minutes, role=user.role)


@router.post("/refresh", response_model=AdminLoginResponse)
def admin_refresh(
    current_admin: AdminUser = Depends(get_current_admin),
    credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme),
) -> AdminLoginResponse:
    """
    Swap a still-valid token for a fresh one, so someone who is working is never signed out mid-task while someone who walks away is
    (the dashboard only calls this while the person is active). The user is re-checked from the database by get_current_admin, so a
    deactivated login cannot renew, and the role in the new token is the current one. A session can never be renewed more than
    JWT_MAX_SESSION_MINUTES after the password was typed.
    """
    claims = decode_payload(credentials.credentials)
    now = datetime.now(timezone.utc)
    started = datetime.fromtimestamp(claims.get("auth", now.timestamp()), tz=timezone.utc)
    if now - started > timedelta(minutes=settings.jwt_max_session_minutes):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired. Log in again.")
    token = create_access_token(subject=current_admin.id, role=current_admin.role, auth_time=started)
    return AdminLoginResponse(access_token=token, expires_in_minutes=settings.jwt_expiry_minutes, role=current_admin.role)


# ---------------------------------------------------------------------------
# Forgot / reset password
# ---------------------------------------------------------------------------

RESET_TOKEN_TTL_MINUTES = 60
# Per account: stops someone mailing-bombing a colleague. Per IP: a generous ceiling against scripted
# abuse (generous because several staff can share one office/proxy address).
FORGOT_PER_ACCOUNT_LIMIT = (5, 3600)
FORGOT_PER_IP_LIMIT = (30, 3600)
RESET_PER_IP_LIMIT = (30, 3600)

_forgot_limiter = SlidingWindowLimiter()
GENERIC_FORGOT_MESSAGE = (
    "If an account matches that username or email and has an email address on file, "
    "we've sent a link to reset the password. It expires in 60 minutes."
)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


_client_ip = client_ip  # the trusted-proxy aware version (a visitor can no longer fake their address in X-Forwarded-For)


def _send_reset_email(to_email: str, username: str, token: str) -> None:
    """Runs after the response is sent (so response time doesn't reveal whether an account exists).
    Never raises - a mail problem is logged, not shown to the (possibly unauthenticated) caller."""
    try:
        if not is_email_configured(kind="loans"):
            logger.warning("Password reset requested for %r but no SMTP server is configured; nothing was sent.", username)
            return
        link = f"{settings.site_url.rstrip('/')}/admin/reset-password?token={token}"
        body = (
            f"Hi {username},\n\n"
            "We received a request to reset the password for your admin account.\n\n"
            f"Set a new password here (the link works once and expires in {RESET_TOKEN_TTL_MINUTES} minutes):\n"
            f"{link}\n\n"
            "If you didn't ask for this, you can ignore this email - your password stays the same.\n\n"
            "Best regards,\n"
            f"{settings.company_name} System."
        )
        send_email(to_email=to_email, subject="Reset your admin password", body_text=body, kind="loans")
    except EmailError as exc:
        logger.warning("Failed to email password reset link to %r: %s", to_email, exc)
    except Exception:  # noqa: BLE001 - background task must never raise
        logger.exception("Unexpected error emailing password reset link to %r", to_email)


@router.post("/forgot-password", response_model=MessageResponse)
def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> MessageResponse:
    """
    Emails a one-time reset link. The reply is identical whether or not the account exists (or has an
    email address), so this can't be used to discover who has an account.
    """
    if _forgot_limiter.check(f"ip:{_client_ip(request)}", *FORGOT_PER_IP_LIMIT) is not None:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many attempts. Please try again later.")

    identifier = payload.identifier.strip()
    if not identifier:
        return MessageResponse(message=GENERIC_FORGOT_MESSAGE)
    lowered = identifier.lower()

    user = (
        db.query(AdminUser)
        .filter(AdminUser.is_active.is_(True))
        .filter((AdminUser.username == identifier) | (func.lower(AdminUser.email) == lowered))
        .first()
    )
    if user is None or not user.email:
        logger.info("Password reset requested for unknown/no-email identifier %r", identifier)
        return MessageResponse(message=GENERIC_FORGOT_MESSAGE)

    # Quietly stop after a few requests for the same account (same reply, no email).
    if _forgot_limiter.check(f"acct:{user.id}", *FORGOT_PER_ACCOUNT_LIMIT) is not None:
        return MessageResponse(message=GENERIC_FORGOT_MESSAGE)

    # A new request replaces any link still waiting to be used.
    now = datetime.now(timezone.utc)
    db.query(PasswordResetToken).filter(
        PasswordResetToken.admin_user_id == user.id, PasswordResetToken.used_at.is_(None)
    ).update({"used_at": now})

    token = secrets.token_urlsafe(32)
    db.add(
        PasswordResetToken(
            admin_user_id=user.id,
            token_hash=_hash_token(token),
            expires_at=now + timedelta(minutes=RESET_TOKEN_TTL_MINUTES),
        )
    )
    db.commit()

    background_tasks.add_task(_send_reset_email, user.email, user.username, token)
    audit_trail.log_event(db, request, action="password_reset_requested", area="auth", actor=user, entity_id=user.id,
                          summary="A password reset link was requested")
    return MessageResponse(message=GENERIC_FORGOT_MESSAGE)


@router.post("/reset-password", response_model=MessageResponse)
def reset_password(payload: ResetPasswordRequest, request: Request, db: Session = Depends(get_db)) -> MessageResponse:
    """Sets a new password from an emailed link. A link works once, and only until it expires."""
    if _forgot_limiter.check(f"reset-ip:{_client_ip(request)}", *RESET_PER_IP_LIMIT) is not None:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many attempts. Please try again later.")

    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="This reset link is invalid or has expired. Please request a new one.",
    )
    now = datetime.now(timezone.utc)
    record = db.query(PasswordResetToken).filter(PasswordResetToken.token_hash == _hash_token(payload.token)).first()
    if record is None or record.used_at is not None:
        raise invalid
    expires_at = record.expires_at if record.expires_at.tzinfo else record.expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        raise invalid
    user = db.query(AdminUser).filter(AdminUser.id == record.admin_user_id).first()
    if user is None or not user.is_active:
        raise invalid

    user.password_hash = hash_password(payload.new_password)
    # Burn this link and any other still-unused ones for the account.
    db.query(PasswordResetToken).filter(
        PasswordResetToken.admin_user_id == user.id, PasswordResetToken.used_at.is_(None)
    ).update({"used_at": now})
    db.commit()
    logger.info("Password reset completed for admin user %r", user.username)
    audit_trail.log_event(db, request, action="password_reset", area="auth", actor=user, entity_id=user.id,
                          summary="Password changed using an emailed reset link")
    return MessageResponse(message="Your password has been reset. You can now sign in.")
