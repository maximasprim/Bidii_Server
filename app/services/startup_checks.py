"""Start-up safety checks on the configuration."""

from __future__ import annotations

import logging

logger = logging.getLogger("bidii.startup")

DEFAULT_JWT_SECRET = "dev-secret-change-in-production"


def is_production(settings) -> bool:
    return str(settings.environment).strip().lower() in {"production", "prod"}


def check_secrets(settings) -> None:
    """
    In production the app refuses to start with the built-in example signing secret (anyone could then forge an admin login), and warns about a
    short one. Anywhere else (development, tests) nothing changes.
    """
    if settings.jwt_secret == DEFAULT_JWT_SECRET:
        if is_production(settings):
            raise RuntimeError("JWT_SECRET is still the built-in example value. Set a long random JWT_SECRET before running in production.")
        logger.warning("JWT_SECRET is the built-in example value - fine for development, never for production.")
    elif len(settings.jwt_secret) < 32:
        logger.warning("JWT_SECRET is shorter than 32 characters. Use a long random value (see the security notes).")
    if settings.admin_password == "changeme123":
        logger.warning("ADMIN_PASSWORD is the built-in example value. It only matters when the first admin is created, but never keep it.")
