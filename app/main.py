import importlib
import logging
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.database import Base, SessionLocal, engine
from app.routers import (
    admin,
    admin_advisor,
    admin_ai,
    admin_ats_config,
    admin_ats_screening,
    admin_ats_vetting,
    admin_audit_trail,
    admin_auth,
    admin_branches,
    admin_jobs,
    admin_interview_prep,
    admin_internal_notifications,
    admin_loan_export,
    admin_loan_tiers,
    admin_news,
    admin_notifications,
    admin_product_routing,
    admin_role_permissions,
    admin_tasks,
    admin_training,
    branches,
    careers,
    contact,
    jobs,
    loan_applications,
    loan_tiers,
    news,
    public_advisor,
    sitemap,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

logger = logging.getLogger("bidii.startup")
settings = get_settings()

from app.services.startup_checks import check_secrets, is_production  # noqa: E402

check_secrets(settings)

# Creates tables if they don't exist yet. Fine for a SQLite-backed project
# like this one; swap for Alembic migrations if you move to Postgres/MySQL
# and need versioned schema changes in production.
if settings.performance_module_enabled:
    # Registers the Staff Performance tables on Base.metadata so the create_all
    # below creates them. With the flag off this never runs and no performance
    # table exists.
    importlib.import_module("app.models.performance")
    importlib.import_module("app.models.performance_survey")  # staff surveys: extra tables, nothing existing is altered

importlib.import_module("app.models.app_migration")  # registers the one-time-steps table so create_all builds it
importlib.import_module("app.models.admin_audit_log")  # registers the audit trail table so create_all builds it
importlib.import_module("app.models.advisor")  # registers the AI advisor tables so create_all builds them
importlib.import_module("app.models.access_role")  # registers the custom dashboard roles table so create_all builds it

Base.metadata.create_all(bind=engine)


def _migrate_schema() -> None:
    """
    Adds columns introduced after a database already existed (role on
    admin_users, requirements/responsibilities on job_openings, image_urls
    on news_articles). Base.metadata.create_all above only creates missing
    TABLES, never missing COLUMNS on tables that already exist, so brand
    new columns need this instead. Safe to run on every startup - each
    statement is skipped once its column is present. Swap for Alembic if
    this project needs more than the occasional additive column.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    statements: list[str] = []

    def _rows_exist(sql: str) -> bool:
        """One-off read used only by guarded data-migrations below (as opposed to the
        ALTER TABLE statements, which are guarded by column-existence instead)."""
        with engine.connect() as check_conn:
            return check_conn.execute(text(sql)).first() is not None

    if "admin_users" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("admin_users")}
        if "role" not in columns:
            statements.append("ALTER TABLE admin_users ADD COLUMN role VARCHAR(20) DEFAULT 'admin'")
        if "branch_id" not in columns:
            statements.append("ALTER TABLE admin_users ADD COLUMN branch_id VARCHAR(36)")
        if "managed_branch_ids" not in columns:
            statements.append("ALTER TABLE admin_users ADD COLUMN managed_branch_ids JSON")
        if "email" not in columns:
            statements.append("ALTER TABLE admin_users ADD COLUMN email VARCHAR(320)")
        if "role" in columns and _rows_exist("SELECT 1 FROM admin_users WHERE role = 'regional_manager' LIMIT 1"):
            statements.append("UPDATE admin_users SET role = 'branch_office_admin' WHERE role = 'regional_manager'")

    if "access_roles" in existing_tables:
        role_columns = {c["name"] for c in inspector.get_columns("access_roles")}
        if "abilities" not in role_columns:
            statements.append("ALTER TABLE access_roles ADD COLUMN abilities JSON")

    if "role_permissions" in existing_tables:
        # Same rename, applied to a saved menu-access override too - a
        # customization saved under the old role name would otherwise
        # become orphaned (referring to a role that no longer exists) and
        # silently stop applying.
        if _rows_exist("SELECT 1 FROM role_permissions WHERE role = 'regional_manager' LIMIT 1"):
            statements.append("UPDATE role_permissions SET role = 'branch_office_admin' WHERE role = 'regional_manager'")

    if "loan_applications" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("loan_applications")}
        if "location" not in columns:
            statements.append("ALTER TABLE loan_applications ADD COLUMN location VARCHAR(200)")
        if "assigned_branch_id" not in columns:
            statements.append("ALTER TABLE loan_applications ADD COLUMN assigned_branch_id VARCHAR(36)")
        if "branch_assignment_method" not in columns:
            statements.append("ALTER TABLE loan_applications ADD COLUMN branch_assignment_method VARCHAR(20)")
        if "assigned_loan_officer_id" not in columns:
            statements.append("ALTER TABLE loan_applications ADD COLUMN assigned_loan_officer_id VARCHAR(36)")
        if "county" not in columns:
            statements.append("ALTER TABLE loan_applications ADD COLUMN county VARCHAR(50)")

    # if "loan_applications" in existing_tables:
    #     columns = {c["name"] for c in inspector.get_columns("loan_applications")}
    #     if "location" not in columns:
    #         statements.append("ALTER TABLE loan_applications ADD COLUMN location VARCHAR(200)")
    #     if "assigned_branch_id" not in columns:
    #         statements.append("ALTER TABLE loan_applications ADD COLUMN assigned_branch_id VARCHAR(36)")
    #     if "branch_assignment_method" not in columns:
    #         statements.append("ALTER TABLE loan_applications ADD COLUMN branch_assignment_method VARCHAR(20)")
    #     if "assigned_loan_officer_id" not in columns:
    #         statements.append("ALTER TABLE loan_applications ADD COLUMN assigned_loan_officer_id VARCHAR(36)")
    #     if "county" not in columns:
    #         statements.append("ALTER TABLE loan_applications ADD COLUMN county VARCHAR(50)")


    if "career_applications" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("career_applications")}
        if "date_available" not in columns:
            statements.append("ALTER TABLE career_applications ADD COLUMN date_available VARCHAR(100)")
        if "desired_pay" not in columns:
            statements.append("ALTER TABLE career_applications ADD COLUMN desired_pay VARCHAR(100)")
        if "location" not in columns:
            statements.append("ALTER TABLE career_applications ADD COLUMN location VARCHAR(200)")
        if "interview_prep_content" not in columns:
            statements.append("ALTER TABLE career_applications ADD COLUMN interview_prep_content JSON")

    if "branches" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("branches")}
        if "county" not in columns:
            statements.append("ALTER TABLE branches ADD COLUMN county VARCHAR(50)")

    if "job_openings" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("job_openings")}
        if "requirements" not in columns:
            statements.append("ALTER TABLE job_openings ADD COLUMN requirements JSON DEFAULT '[]'")
        if "responsibilities" not in columns:
            statements.append("ALTER TABLE job_openings ADD COLUMN responsibilities JSON DEFAULT '[]'")
        if "application_deadline" not in columns:
            statements.append("ALTER TABLE job_openings ADD COLUMN application_deadline DATE")
        if "jd_content" not in columns:
            statements.append("ALTER TABLE job_openings ADD COLUMN jd_content JSON")

    if "news_articles" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("news_articles")}
        if "image_urls" not in columns:
            statements.append("ALTER TABLE news_articles ADD COLUMN image_urls JSON DEFAULT '[]'")

    # AI ATS Evaluation columns - added after ats_configurations /
    # ats_screening_results already existed on some deployments. All
    # default to the weighted-scoring behavior (evaluation_mode='weighted',
    # everything AI-related NULL/empty), so this is a no-op for anyone not
    # opting into AI evaluation.
    if "ats_configurations" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("ats_configurations")}
        if "evaluation_mode" not in columns:
            statements.append("ALTER TABLE ats_configurations ADD COLUMN evaluation_mode VARCHAR(20) DEFAULT 'weighted'")
        if "ai_provider" not in columns:
            statements.append("ALTER TABLE ats_configurations ADD COLUMN ai_provider VARCHAR(20)")
        if "ai_model" not in columns:
            statements.append("ALTER TABLE ats_configurations ADD COLUMN ai_model VARCHAR(100)")
        if "strictness" not in columns:
            statements.append("ALTER TABLE ats_configurations ADD COLUMN strictness VARCHAR(20) DEFAULT 'balanced'")

    if "ats_screening_results" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("ats_screening_results")}
        if "evaluation_method" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN evaluation_method VARCHAR(20) DEFAULT 'weighted'")
        if "ai_provider" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN ai_provider VARCHAR(20)")
        if "ai_model" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN ai_model VARCHAR(100)")
        if "ai_strengths" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN ai_strengths JSON DEFAULT '[]'")
        if "ai_weaknesses" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN ai_weaknesses JSON DEFAULT '[]'")
        if "ai_explanation" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN ai_explanation TEXT")
        if "ai_fallback_reason" not in columns:
            statements.append("ALTER TABLE ats_screening_results ADD COLUMN ai_fallback_reason TEXT")

    # Batch-rescreening's AI model fallback chain (see
    # _run_batch_screening_job in admin_ats_screening.py) - added after
    # ats_batch_jobs already existed on some deployments, same as the
    # blocks above. Defaults to NULL (no note) for every existing row.
    if "ats_batch_jobs" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("ats_batch_jobs")}
        if "model_fallback_note" not in columns:
            statements.append("ALTER TABLE ats_batch_jobs ADD COLUMN model_fallback_note TEXT")

    # Tasks module: columns added after the tasks table first shipped (create_all never adds columns to an existing table).
    if "tasks" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("tasks")}
        if "source_type" not in columns:
            statements.append("ALTER TABLE tasks ADD COLUMN source_type VARCHAR(30)")
        if "source_id" not in columns:
            statements.append("ALTER TABLE tasks ADD COLUMN source_id VARCHAR(36)")
        if "last_reminded_on" not in columns:
            statements.append("ALTER TABLE tasks ADD COLUMN last_reminded_on DATE")
    if "contact_messages" in existing_tables:
        columns = {c["name"] for c in inspector.get_columns("contact_messages")}
        if "handled_at" not in columns:
            statements.append("ALTER TABLE contact_messages ADD COLUMN handled_at TIMESTAMP WITH TIME ZONE")
        if "handled_by_id" not in columns:
            statements.append("ALTER TABLE contact_messages ADD COLUMN handled_by_id VARCHAR(36)")

    if "performance_roles" in existing_tables:
        # Job role -> suggested dashboard role for new logins (nullable, so existing rows are untouched).
        pr_columns = {c["name"] for c in inspector.get_columns("performance_roles")}
        if "default_access_role" not in pr_columns:
            statements.append("ALTER TABLE performance_roles ADD COLUMN default_access_role VARCHAR(20)")
            # Job role -> how often it is appraised (nullable = every quarter, so existing rows behave exactly as before).
        if "appraisal_cadence" not in pr_columns:
            statements.append("ALTER TABLE performance_roles ADD COLUMN appraisal_cadence VARCHAR(10)")

    if not statements:
        return

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            # If another session (e.g. the deployed server starting at the same moment) holds a lock on one of these
            # tables, fail with a clear error after 15s instead of waiting forever with no output.
            conn.execute(text("SET LOCAL lock_timeout = '15s'"))
        for statement in statements:
            conn.execute(text(statement))
    logger.info("Applied %d schema migration statement(s): %s", len(statements), statements)


def _migrate_loan_status_enum() -> None:
    """
    Adds the "assigned", "in_progress" and "withdrawn" LoanApplicationStatus values to the database.

    On SQLite (local dev, this project's tests) the `status` column is a
    plain VARCHAR with no DB-level constraint - the Python enum is the
    only thing validating it, so a new member Just Works with no schema
    change at all.

    On Postgres (this project's real deployment - see .env's
    DATABASE_URL), SQLAlchemy's Enum() type instead creates and uses a
    real native ENUM TYPE, which Postgres enforces strictly: inserting or
    updating a row to a value the type doesn't already know about fails
    at the database level, no matter what the Python-side enum says. This
    function is what actually makes "assigned" usable there.

    Looks up the real enum type name from Postgres's own catalog rather
    than assuming SQLAlchemy named it "loanapplicationstatus" (its
    default, but a wrong guess here would either silently no-op against
    a type that doesn't exist, or - worse - alter the wrong type), then
    runs `ALTER TYPE ... ADD VALUE IF NOT EXISTS`, which Postgres 12+
    supports directly and safely re-runs on every startup.

    Wrapped so it can NEVER take the app down: this only unlocks one new
    optional status value, so a real failure here (unreachable DB,
    ancient Postgres without IF NOT EXISTS support, insufficient
    privileges) should degrade to "the 'assigned' status doesn't work
    yet" - loudly logged for a human to fix - never to "the whole app
    won't start".
    """
    if engine.dialect.name != "postgresql":
        return

    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            enum_type_name = conn.execute(
                text(
                    "SELECT udt_name FROM information_schema.columns "
                    "WHERE table_name = 'loan_applications' AND column_name = 'status'"
                )
            ).scalar()
        if not enum_type_name:
            return  # Table/column doesn't exist yet - Base.metadata.create_all above will have made it correctly already.

        # One statement per transaction (ADD VALUE can't share one with other work on older Postgres).
        for value in ("assigned", "in_progress", "withdrawn"):
            with engine.begin() as conn:
                conn.execute(text(f'ALTER TYPE "{enum_type_name}" ADD VALUE IF NOT EXISTS \'{value}\''))
        logger.info("Confirmed Postgres enum type %r includes 'assigned', 'in_progress' and 'withdrawn'.", enum_type_name)
    except Exception:
        logger.exception(
            "Couldn't confirm/add the 'assigned' loan application status on Postgres - "
            "that specific status value may not be settable until this is fixed. "
            "Everything else is unaffected."
        )


_migrate_loan_status_enum()


def _migrate_ats_audit_action_enum() -> None:
    """
    Adds the 'ai_evaluation_failed' and 'ai_fallback_to_weighted'
    ATSAuditAction values to the database - same situation, and same fix,
    as _migrate_loan_status_enum above: on Postgres this column is a real
    native ENUM TYPE, so a value the Python model knows about but the DB
    type doesn't causes every insert using it to fail outright (and, since
    that insert normally shares a transaction with the actual screening
    result, takes the whole commit down with it - not just the audit log
    entry). See that function's docstring for the full rationale; this is
    the same approach applied to app.models.ats.ATSAuditAction instead of
    LoanApplicationStatus.
    """
    if engine.dialect.name != "postgresql":
        return
 
    from sqlalchemy import text
 
    try:
        with engine.connect() as conn:
            enum_type_name = conn.execute(
                text(
                    "SELECT udt_name FROM information_schema.columns "
                    "WHERE table_name = 'ats_audit_log' AND column_name = 'action'"
                )
            ).scalar()
        if not enum_type_name:
            return  # Table/column doesn't exist yet - Base.metadata.create_all above will have made it correctly already.
 
        with engine.begin() as conn:
            conn.execute(text(f'ALTER TYPE "{enum_type_name}" ADD VALUE IF NOT EXISTS \'ai_evaluation_failed\''))
        with engine.begin() as conn:
            conn.execute(text(f'ALTER TYPE "{enum_type_name}" ADD VALUE IF NOT EXISTS \'ai_fallback_to_weighted\''))
        logger.info(
            "Confirmed Postgres enum type %r includes 'ai_evaluation_failed' and 'ai_fallback_to_weighted'.",
            enum_type_name,
        )
    except Exception:
        logger.exception(
            "Couldn't confirm/add the AI-fallback ATSAuditAction values on Postgres - AI screening falling "
            "back to weighted scoring may fail for affected candidates until this is fixed. Everything else "
            "is unaffected."
        )
 
 
_migrate_ats_audit_action_enum()


_migrate_schema()


def _add_new_menus_to_saved_roles() -> None:
    """Tasks and Training & Orientation are new, configurable menus: roles with a saved custom setup keep access (once)."""
    from app.services.role_permissions import TASKS_PATH, TRAINING_PATH, append_menus_once

    db = SessionLocal()
    try:
        n = append_menus_once(db, "menus:tasks-training", [TASKS_PATH, TRAINING_PATH])
        if n:
            logger.info("Added the Tasks and Training menus to %d saved role setting(s).", n)
    except Exception:
        db.rollback()
        logger.exception("Couldn't add the new menus to saved role settings (roles can still be edited by hand).")
    finally:
        db.close()


_add_new_menus_to_saved_roles()


def _backfill_auto_tasks() -> None:
    """
    One-off catch-up so work that was already open before Tasks existed shows up on people's lists.

    Runs in a background thread so a big backlog (or a slow database connection) can never hold up the app
    starting, and takes a database-wide lock so two servers starting together (say your laptop and Render)
    don't both create the same tasks.
    """
    import threading

    def _run() -> None:
        from sqlalchemy import text

        from app.services.auto_tasks import backfill_open_work

        lock_conn = None
        try:
            if engine.dialect.name == "postgresql":
                lock_conn = engine.connect()
                if not lock_conn.execute(text("SELECT pg_try_advisory_lock(727001)")).scalar():
                    logger.info("Automatic-task backfill is already running elsewhere - skipping.")
                    return
            db = SessionLocal()
            try:
                logger.info("Automatic-task backfill started (in the background).")
                backfill_open_work(db)
                logger.info("Automatic-task backfill finished.")
            finally:
                db.close()
        except Exception:
            logger.exception("Automatic-task backfill failed (the rest of the app is unaffected).")
        finally:
            if lock_conn is not None:
                try:
                    lock_conn.execute(text("SELECT pg_advisory_unlock(727001)"))
                except Exception:
                    pass
                lock_conn.close()

    threading.Thread(target=_run, name="auto-task-backfill", daemon=True).start()


def _bootstrap_first_admin() -> None:
    """
    Seeds one admin user from ADMIN_USERNAME/ADMIN_PASSWORD in .env, but
    only if the admin_users table is completely empty - after the first
    admin exists, further admins are created from the dashboard itself
    (POST /api/admin/users), not by editing .env and restarting.
    """
    # Imported here rather than at module level to avoid a circular import
    # at import time (app.models.admin_user -> app.database -> app.main).
    from app.models.admin_user import AdminUser
    from app.services.auth import hash_password

    db = SessionLocal()
    try:
        if db.query(AdminUser).first() is not None:
            return
        db.add(
            AdminUser(
                username=settings.admin_username,
                password_hash=hash_password(settings.admin_password),
                role="admin",
            )
        )
        db.commit()
        logger.info("Seeded first admin user %r from .env - change this password after logging in.", settings.admin_username)
    finally:
        db.close()


_bootstrap_first_admin()
_backfill_auto_tasks()


def _bootstrap_loan_tiers() -> None:
    """
    Seeds the original static tier data into the loan_tiers table, but only
    if that table is completely empty - this is a one-time migration from
    "tiers hardcoded in Python" to "tiers configured by an admin," not a
    sync that runs on every startup. Once seeded, all further changes go
    through the admin Loan Terms page, not this function or a restart.
    """
    from app.data.seed_loan_tiers import SEED_LOAN_TIERS
    from app.models.loan_tier import LoanTier

    db = SessionLocal()
    try:
        if db.query(LoanTier).first() is not None:
            return
        for tier_data in SEED_LOAN_TIERS:
            db.add(LoanTier(**tier_data))
        db.commit()
        logger.info("Seeded %d initial loan tiers.", len(SEED_LOAN_TIERS))
    finally:
        db.close()


_bootstrap_loan_tiers()


def _bootstrap_branches() -> None:
    """
    Same one-time migration pattern as _bootstrap_loan_tiers above, for
    the `branches` table - seeds the original hardcoded branch list (that
    used to live in src/data/content.ts on the frontend) only if the
    table is completely empty. Once seeded, further changes go through
    the admin Branches page, not this function or a restart.
    """
    from app.data.seed_branches import SEED_BRANCHES
    from app.models.branch import Branch

    db = SessionLocal()
    try:
        if db.query(Branch).first() is not None:
            return
        for branch_data in SEED_BRANCHES:
            db.add(Branch(**branch_data))
        db.commit()
        logger.info("Seeded %d initial branches.", len(SEED_BRANCHES))
    finally:
        db.close()


_bootstrap_branches()


def _bootstrap_performance() -> None:
    """Seeds performance defaults and appends the new menus to saved role overrides. Idempotent."""
    from app.services.performance_bootstrap import bootstrap_performance

    db = SessionLocal()
    try:
        bootstrap_performance(db)
    finally:
        db.close()


if settings.performance_module_enabled:
    _bootstrap_performance()

# The interactive API documentation (/docs, /redoc, /openapi.json) lists every route; it stays on in development and is off in production.
_docs_kwargs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if is_production(settings) else {}

app = FastAPI(
    title=settings.app_name,
    description="Backend API for the Bidii Credit website (contact, loan applications, careers).",
    version="0.1.0",
    **_docs_kwargs,
)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
if is_production(settings):
    SECURITY_HEADERS["Strict-Transport-Security"] = "max-age=15552000"


from app.services import audit_trail  # noqa: E402

audit_trail.install(app)


@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response

# Compress responses over 1 KB (big JSON lists shrink to a fraction of their size).
# Added before CORS so CORS stays the outermost layer and still decorates every response.
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _sanitize_errors(errors: list[dict]) -> list[dict]:
    """
    Pydantic can embed the raw exception instance in an error's ctx.error
    field (e.g. when a @model_validator raises ValueError) - that's not
    JSON-serializable, so stringify it before this ever reaches json.dumps.
    """
    cleaned = []
    for error in errors:
        error = dict(error)
        ctx = error.get("ctx")
        if isinstance(ctx, dict) and "error" in ctx:
            ctx = dict(ctx)
            ctx["error"] = str(ctx["error"])
            error["ctx"] = ctx
        cleaned.append(error)
    return cleaned


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    Returns a consistent { success, message, errors } shape on validation
    failure instead of FastAPI's default body, so any frontend error
    handling only has to understand one error format across this API.
    """
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "success": False,
            "message": "Validation failed.",
            "errors": _sanitize_errors(exc.errors()),
        },
    )


@app.get("/api/health", tags=["health"])
def health_check() -> dict:
    return {"status": "ok", "service": settings.app_name}


app.include_router(contact.router)
app.include_router(loan_applications.router)
app.include_router(careers.router)
app.include_router(admin_auth.router)
app.include_router(admin_advisor.router)
app.include_router(admin.router)
app.include_router(news.router)
app.include_router(sitemap.router)
app.include_router(admin_news.router)
app.include_router(jobs.router)
app.include_router(admin_jobs.router)
app.include_router(admin_interview_prep.router)
app.include_router(admin_internal_notifications.router)
app.include_router(loan_tiers.router)
app.include_router(admin_loan_tiers.router)
app.include_router(admin_loan_export.router)
app.include_router(admin_ats_config.router)
app.include_router(admin_ats_screening.router)
app.include_router(admin_ats_vetting.router)
app.include_router(admin_ai.router)
app.include_router(admin_role_permissions.router)
app.include_router(admin_notifications.router)
app.include_router(branches.router)
app.include_router(public_advisor.router)
app.include_router(admin_branches.router)
app.include_router(admin_product_routing.router)
app.include_router(admin_tasks.router)
app.include_router(admin_training.router)
app.include_router(admin_audit_trail.router)

if settings.performance_module_enabled:
    from app.routers import (
        admin_performance,
        admin_performance_360,
        admin_performance_appraisals,
        admin_performance_colleagues,
        admin_performance_cascade,
        admin_performance_entries,
        admin_performance_files,
        admin_performance_governance,
        admin_performance_insights,
        admin_performance_notifications,
        admin_performance_ops,
        admin_performance_pack,
        admin_performance_import,
        admin_performance_import_versions,
        admin_performance_org,
        admin_performance_reports,
        admin_performance_roles,
        admin_performance_targets,
        admin_performance_roles,
        admin_performance_surveys,
        admin_performance_targets,
    )

    app.include_router(admin_performance.router)
    app.include_router(admin_performance_roles.router)
    app.include_router(admin_performance_org.router)
    app.include_router(admin_performance_targets.router)
    app.include_router(admin_performance_entries.router)
    app.include_router(admin_performance_appraisals.router)
    app.include_router(admin_performance_files.router)
    app.include_router(admin_performance_import_versions.router)  # before the import router: /versions is not an import id
    app.include_router(admin_performance_import.router)
    app.include_router(admin_performance_reports.router)
    app.include_router(admin_performance_insights.router)
    app.include_router(admin_performance_governance.router)
    app.include_router(admin_performance_notifications.router)
    app.include_router(admin_performance_ops.router)
    app.include_router(admin_performance_360.router)
    app.include_router(admin_performance_colleagues.router)
    app.include_router(admin_performance_surveys.router)
    app.include_router(admin_performance_cascade.router)
    app.include_router(admin_performance_pack.router)
    app.include_router(admin_performance_ops.internal)
    app.include_router(admin_performance_pack.internal)

# Self-contained admin dashboard (login, stats, submissions) - a static
# HTML/CSS/JS page with no build step, served at /admin/. It talks to the
# /api/admin/* endpoints above using a bearer token from /api/admin/login.
_STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/admin", StaticFiles(directory=_STATIC_DIR / "admin", html=True), name="admin")