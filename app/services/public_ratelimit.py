"""
Abuse limits for the things anyone on the internet can reach: the admin login and the public forms.

In memory and per process (like the limits on the AI endpoints): enough to stop a script guessing passwords or flooding a form, which is the
threat. With several workers each counts separately, so the real limit is a little higher. The limits are generous on purpose - a branch
sharing one internet connection, or a person who mistypes a password a few times, must never be locked out of normal use.
"""

from __future__ import annotations

import threading
import time
from collections import deque

from fastapi import HTTPException, Request, status

from app.config import get_settings


def client_ip(request: Request) -> str:
    """
    The visitor's address as seen by OUR proxy. X-Forwarded-For lists every address the request passed through, oldest first, and the
    proxy in front of us appends the address it saw at the END. Whatever a visitor writes at the start of the header is theirs to fake, so it
    is never used.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        hops = max(1, get_settings().trusted_proxy_hops)
        if parts:
            return parts[-hops] if len(parts) >= hops else parts[0]
    return request.client.host if request.client else "unknown"


class AbuseLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, window: int, now: float) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - window:
            hits.popleft()
        return hits

    def wait_if_full(self, key: str, limit: int, window: int, now: float | None = None) -> int | None:
        """Seconds until `key` may try again if it already used its allowance (does not count a hit), else None."""
        t = time.monotonic() if now is None else now
        with self._lock:
            hits = self._trim(key, window, t)
            if len(hits) >= limit:
                return max(1, int(hits[0] + window - t) + 1)
            return None

    def hit(self, key: str, window: int, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        with self._lock:
            self._trim(key, window, t).append(t)

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            

limiter = AbuseLimiter()


def _too_many(wait: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many attempts. Please try again in about {max(1, (wait + 59) // 60)} minute(s).",
        headers={"Retry-After": str(wait)},
    )


# --- Admin login: only FAILED attempts count, so normal use never gets near these. -----------------------------------------------
LOGIN_WINDOW = 15 * 60
LOGIN_PER_ACCOUNT_AND_IP = 8   # wrong passwords for one username from one address
LOGIN_PER_IP = 40              # wrong passwords from one address, any usernames


def login_keys(request: Request, username: str) -> tuple[str, str]:
    ip = client_ip(request)
    return f"login:{ip}:{username.strip().lower()}", f"login-ip:{ip}"


def check_login_allowed(request: Request, username: str) -> None:
    pair, ip_key = login_keys(request, username)
    wait = limiter.wait_if_full(pair, LOGIN_PER_ACCOUNT_AND_IP, LOGIN_WINDOW) or limiter.wait_if_full(ip_key, LOGIN_PER_IP, LOGIN_WINDOW)
    if wait is not None:
        raise _too_many(wait)


def record_login_failure(request: Request, username: str) -> None:
    pair, ip_key = login_keys(request, username)
    limiter.hit(pair, LOGIN_WINDOW)
    limiter.hit(ip_key, LOGIN_WINDOW)


def record_login_success(request: Request, username: str) -> None:
    limiter.clear(login_keys(request, username)[0])


# --- Public forms: every submission counts. -----------------------------------------------------------------------------------------
def public_form_limit(name: str, limit: int, window_seconds: int = 3600):
    """Use as `dependencies=[Depends(public_form_limit("contact", 20))]`: at most `limit` submissions per visitor address per window."""

    def dependency(request: Request) -> None:
        key = f"form:{name}:{client_ip(request)}"
        wait = limiter.wait_if_full(key, limit, window_seconds)
        if wait is not None:
            raise _too_many(wait)
        limiter.hit(key, window_seconds)

    return dependency
