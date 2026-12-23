from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """
    Central app configuration. Values can be overridden via environment
    variables or a .env file (see .env.example) without touching code -
    e.g. CORS_ORIGINS for a production frontend domain, DATABASE_URL to
    switch off SQLite.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Bidii Credit API"
    environment: str = "development"

    database_url: str = f"sqlite:///{BASE_DIR / 'bidii.db'}"

    #Recently added supabase bucket for file uploads - Supabase configuration
    supabase_url: str
    supabase_service_role_key: str
    supabase_bucket: str = "Bidii-Uploads"

    # Comma-separated list of allowed frontend origins. Defaults cover the
    # Vite dev server and preview server ports used by the Bidii Credit
    # frontend during local development.
    cors_origins: str = "http://localhost:5173, https://www.bidiicreditkenya.co.ke, http://localhost:5174, http://127.0.0.1:5173, http://localhost:4173, http://127.0.0.1:4173"

    upload_dir: Path = BASE_DIR / "uploads"
    max_upload_size_mb: int = 5

    # The live public frontend's canonical URL (no trailing slash) - used
    # only by app/routers/sitemap.py to build absolute <loc> URLs. Override
    # via .env if you ever point this backend at a staging frontend.
    site_url: str = "https://www.bidiicreditkenya.co.ke"

    # Admin dashboard auth. Change these in production via .env - the
    # defaults here are only so the app runs out of the box in dev.
    admin_username: str = "admin"
    admin_password: str = "changeme123"
    jwt_secret: str = "dev-secret-change-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expiry_minutes: int = 480   # how long a login token lasts; while someone is active it is renewed (see /api/admin/refresh)
    # How many proxies sit in front of the app and append to X-Forwarded-For (Render's load balancer = 1). Only the entry that many
    # places from the END is trusted as the visitor's address; anything a visitor writes in that header further left is ignored.
    trusted_proxy_hops: int = 1
    # An open task that is this many days past its due date is raised to Urgent (once). 0 switches the raising off.
    task_urgent_after_overdue_days: int = 5
    jwt_max_session_minutes: int = 720  # however active, a session can never be renewed past this long after the password was typed

    # --- AI ATS Evaluation / AI Job Generation ---------------------------
    # All optional. Weighted scoring (the original ATS) works with none of
    # these set. AI Evaluation only becomes usable once the relevant key is
    # present here - see app/services/ai_providers/factory.py, the single
    # place that reads these. Never sent to the frontend; only a per-provider
    # `configured: true/false` boolean is exposed via GET /api/admin/ai/providers.
    openai_api_key: str | None = None
    openai_default_model: str = "gpt-4o-mini"
    gemini_api_key: str | None = None
    gemini_default_model: str = "gemini-1.5-flash"
    ai_request_timeout_seconds: int = 30

    # AI Advisor (the floating chat on the dashboard). Off until you set ADVISOR_ENABLED=true AND an AI key above exists.
    advisor_enabled: bool = False
    # Public website assistant (no login). Off until PUBLIC_ADVISOR_ENABLED=true AND an AI key exists. Daily cap bounds the AI bill.
    public_advisor_enabled: bool = False
    public_advisor_daily_cap: int = 3000

    # How many candidates the async batch-screening endpoint
    # (POST /api/admin/ats/screening/jobs/{job_id}/screen-all/async) scores
    # concurrently. Each unit of concurrency makes its own AI provider call,
    # so this should stay comfortably under your provider's requests-per-
    # minute limit (e.g. Gemini's free tier is a handful of RPM) - a value
    # that's too high just trades "slow" for "lots of 429s". Tune per your
    # actual provider tier; does not affect the original synchronous
    # /screen-all endpoint, which remains fully sequential.
    ai_batch_max_workers: int = 5
    # How many consecutive rate-limit failures against the CURRENT AI
    # model, inside one batch run, before that run moves the remaining
    # candidates on to the next model - see _ai_fallback_chain /
    # _run_batch_screening_job in admin_ats_screening.py. Once every
    # model in that chain has hit this threshold, the rest of the batch
    # falls back to weighted scoring instead of continuing to burn
    # through a quota on requests that will also fail. Renamed in spirit
    # only (kept the same setting name to avoid an unnecessary .env
    # change) - it used to mean "stop the batch"; it now means "try
    # something else before giving up".
    ai_batch_rate_limit_stop_threshold: int = 5

    # For the "export to Google Sheets" loan-applications export (see
    # app/routers/admin_loan_export.py). A Google Cloud service account
    # with the Sheets API and Drive API enabled - set this to EITHER the
    # path to the downloaded JSON key file, OR the JSON key's contents
    # pasted directly into the env var (handy on hosts like Render where
    # uploading a file alongside the deploy isn't convenient). Leave unset
    # to leave that export option disabled - the plain .xlsx export below
    # works regardless and needs no Google setup at all.
    google_service_account_json: str | None = None

    # Formal JD saves normally just WARN when "% of time" doesn't total 100 (see
    # app/services/jd_validation.py) so nothing that worked before is rejected.
    # Set JD_ENFORCE_TOTAL_100=true to make the save endpoint refuse such JDs.
    jd_enforce_total_100: bool = False

    # --- Outbound candidate email notifications --------------------------
    # All optional. When smtp_host is unset, the notification system skips
    # sending and logs a "skipped_not_configured" entry instead of raising
    # - see app/services/email_sender.py. Never sent to the frontend.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True
    smtp_from_email: str | None = None
    smtp_from_name: str = "Bidii Credit HR"
    company_name: str = "Bidii Credit"

    # --- Outbound loan-application email notifications (optional) --------
    # Lets loan-application emails (new application -> branch/ops admins,
    # or a single routed loan officer) go out from a separate mailbox -
    # e.g. loans@bidiicreditkenya.co.ke - instead of the recruitment inbox
    # above. Every field here is optional and falls back independently to
    # its SMTP_* counterpart when unset (see
    # app/services/email_sender.py::_resolve_profile), so:
    #   - leaving all of these unset keeps today's behaviour exactly as-is
    #     (loan emails still go out via the SMTP_* candidate identity), and
    #   - setting just SMTP_LOANS_FROM_EMAIL/SMTP_LOANS_FROM_NAME sends
    #     loan emails with a different From: address/name while still
    #     authenticating with the same SMTP_* account, if your mail server
    #     allows sending as an alias of that account, or
    #   - setting SMTP_LOANS_HOST/PORT/USERNAME/PASSWORD too logs into a
    #     fully separate mailbox for loan emails.
    smtp_loans_host: str | None = None
    smtp_loans_port: int | None = None
    smtp_loans_username: str | None = None
    smtp_loans_password: str | None = None
    smtp_loans_use_tls: bool | None = None
    smtp_loans_from_email: str | None = None
    smtp_loans_from_name: str = "Bidii Credit"

    # --- Staff Performance module (see PERFORMANCE_MODULE.md) -------------
    # Master rollback switch. False (the default) means the module does not
    # exist as far as the running app is concerned: no routes, no tables
    # created, no seeds, no extra menus or roles. Flip to true and restart to
    # enable; flip back and restart to roll back (data is left untouched).
    performance_module_enabled: bool = False
    # Shared secret for the cron-called digest/reminder endpoint. Unset means
    # that endpoint rejects every call.
    performance_cron_token: str | None = None
    # Optional reminder channels for the performance module. Email uses the existing "loans" SMTP identity.
    # SMS uses Africa's Talking; leave unset to keep SMS off.
    performance_sms_username: str | None = None
    performance_sms_api_key: str | None = None
    performance_sms_sender_id: str | None = None
    
    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
