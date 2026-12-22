import os
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings

# Computed once at import time; can be overridden by OPTIMIZATION_POOL_WORKERS env var.
_default_pool_workers = max(1, (os.cpu_count() or 2) - 1)


class Settings(BaseSettings):
    # ── Database ──────────────────────────────────────────────────────────────
    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str
    postgres_port: int = 9900

    # ── SMTP ──────────────────────────────────────────────────────────────────
    smtp_server: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: str
    smtp_password: str
    from_email: str
    from_name: str = "RationSmart Feed Formulation"

    # ── Feed sync emails (services/feed_sync_notify.py) ───────────────────────
    # After every feed sync (scheduled, Sync now, file upload) each active admin
    # gets one email with the result. False = no sync emails (e.g. a Test server
    # during automated test runs). The label starts every subject ("[Test] ...");
    # empty = the host of api_base_url.
    feed_sync_email_enabled: bool = True
    email_env_label: str = ""

    # ── AWS S3 (Phase 5: replaced by Azure Blob Storage) ──────────────────────
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_region: str = "ap-southeast-2"
    aws_s3_bucket: str = "ucd-reports"

    # ── Storage backend selection (STORAGE_BACKEND=aws|azure) ─────────────────
    # Default "aws" keeps the current behaviour. Production sets "azure"; the Test server
    # has no such line and stays on S3.
    storage_backend: Literal["aws", "azure"] = "aws"

    # ── Azure Blob Storage ────────────────────────────────────────────────────
    # No key and no connection string: the VM signs in with its managed identity
    # (Storage Blob Data Contributor on the account; shared-key access is off).
    azure_storage_account: str = ""
    azure_storage_container: str = "reports"

    # ── Security ──────────────────────────────────────────────────────────────
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60 * 24 * 7  # 7 days

    # ── Optimization ──────────────────────────────────────────────────────────
    optimization_pool_workers: int = _default_pool_workers
    allow_infeasible_reports: bool = False
    nsga3_verbose: bool = False

    # ── PIN migration ─────────────────────────────────────────────────────────
    force_pin_reset_for_legacy_users: bool = True

    # ── Redis ─────────────────────────────────────────────────────────────────
    redis_url: str = "redis://localhost:6379/0"

    # ── Feed library wipe (DELETE /v1/admin/feeds) ────────────────────────────
    # Off unless a server's .env turns it on (Test only); the backup goes to
    # backup_dir first (~/rationsmart/backups, mounted at /backups in the api).
    allow_feed_library_wipe: bool = False
    backup_dir: str = "/backups"

    # ── CORS ──────────────────────────────────────────────────────────────────
    allowed_origins: str = "http://localhost:3000,http://localhost:8080"

    # ── App ───────────────────────────────────────────────────────────────────
    workers: int = 3
    api_base_url: str

    # ── Logging ───────────────────────────────────────────────────────────────
    # DEBUG, INFO, WARNING or ERROR (case ignored); anything else falls back to INFO
    # with a warning line. Noisy libraries stay at WARNING whatever this says.
    log_level: str = "INFO"

    @field_validator("storage_backend", mode="before")
    @classmethod
    def _normalise_storage_backend(cls, value):
        """Accept "Azure", " azure " and an empty value (= the default, "aws")."""
        if isinstance(value, str):
            value = value.strip().lower()
            return value or "aws"
        return value

    @field_validator("azure_storage_account", "azure_storage_container", mode="before")
    @classmethod
    def _strip_azure_names(cls, value):
        return value.strip() if isinstance(value, str) else value

    @property
    def database_url(self) -> str:
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    model_config = {"env_file": ".env", "case_sensitive": False}


settings = Settings()
