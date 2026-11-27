"""Configuration for the FastAPI application."""

from dataclasses import dataclass
from os import environ
from pathlib import Path

from dotenv import load_dotenv

from edm_auditor.database.connection import (
    DEFAULT_MAX_OVERFLOW,
    DEFAULT_POOL_SIZE,
    normalize_database_url,
)

DEFAULT_DATABASE_URL = "sqlite:///data/edm_auditor.sqlite3"
DEFAULT_UPLOAD_DIR = Path("data/uploads")
DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
DEFAULT_SOURCE_LANGUAGE = "auto"
DEFAULT_MODEL_CONFIG = Path("config/models.toml")
DEFAULT_RAG_INDEX_PATH = Path("data/rag-index.sqlite3")
DEFAULT_LOG_FILE = Path("data/debug.log")
DEFAULT_AUTH_COOKIE_NAME = "edm_session"
DEFAULT_AUTH_SESSION_TTL_HOURS = 24
DEFAULT_JOB_EXECUTION_MODE = "embedded"
DEFAULT_JOB_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_JOB_LEASE_TIMEOUT_SECONDS = 120.0
DEFAULT_WORKER_CONCURRENCY = 1
VALID_JOB_EXECUTION_MODES = frozenset({"embedded", "worker", "inline"})


def _env_bool(name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_csv(name: str) -> tuple[str, ...]:
    raw = environ.get(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True, slots=True)
class ApiSettings:
    database_url: str = DEFAULT_DATABASE_URL
    upload_dir: Path = DEFAULT_UPLOAD_DIR
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    source_language: str = DEFAULT_SOURCE_LANGUAGE
    model_config: Path = DEFAULT_MODEL_CONFIG
    rag_index_path: Path = DEFAULT_RAG_INDEX_PATH
    log_file: Path = DEFAULT_LOG_FILE
    auth_cookie_name: str = DEFAULT_AUTH_COOKIE_NAME
    auth_cookie_secure: bool = False
    auth_session_ttl_hours: int = DEFAULT_AUTH_SESSION_TTL_HOURS
    trusted_origins: tuple[str, ...] = ()
    trace_log_bodies: bool = False
    expose_docs: bool = True
    initial_admin_username: str | None = None
    initial_admin_email: str | None = None
    initial_admin_password: str | None = None
    db_pool_size: int = DEFAULT_POOL_SIZE
    db_max_overflow: int = DEFAULT_MAX_OVERFLOW
    job_execution_mode: str = DEFAULT_JOB_EXECUTION_MODE
    job_poll_interval_seconds: float = DEFAULT_JOB_POLL_INTERVAL_SECONDS
    job_lease_timeout_seconds: float = DEFAULT_JOB_LEASE_TIMEOUT_SECONDS
    worker_concurrency: int = DEFAULT_WORKER_CONCURRENCY

    @classmethod
    def from_env(cls) -> "ApiSettings":
        for candidate in [
            Path.cwd() / ".env",
            Path.cwd() / "backend" / ".env",
            Path(__file__).resolve().parents[3] / ".env",
            Path(__file__).resolve().parents[3] / "backend" / ".env",
        ]:
            if candidate.exists():
                load_dotenv(candidate)

        model_cfg_env = environ.get("EDM_MODEL_CONFIG")
        if model_cfg_env:
            model_cfg_path = Path(model_cfg_env)
        elif DEFAULT_MODEL_CONFIG.exists():
            model_cfg_path = DEFAULT_MODEL_CONFIG
        elif (Path("backend") / DEFAULT_MODEL_CONFIG).exists():
            model_cfg_path = Path("backend") / DEFAULT_MODEL_CONFIG
        else:
            model_cfg_path = Path(__file__).resolve().parents[3] / "backend" / DEFAULT_MODEL_CONFIG

        log_file_env = environ.get("EDM_LOG_FILE")
        if log_file_env:
            log_file_path = Path(log_file_env)
        elif Path("data").exists():
            log_file_path = Path("data/debug.log")
        elif Path("backend/data").exists():
            log_file_path = Path("backend/data/debug.log")
        else:
            log_file_path = Path(__file__).resolve().parents[3] / "backend" / "data" / "debug.log"

        return cls(
            database_url=normalize_database_url(
                environ.get("EDM_DATABASE_URL", DEFAULT_DATABASE_URL)
            ),
            upload_dir=Path(environ.get("EDM_UPLOAD_DIR", str(DEFAULT_UPLOAD_DIR))),
            max_upload_bytes=int(
                environ.get("EDM_MAX_UPLOAD_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES))
            ),
            source_language=environ.get(
                "EDM_SOURCE_LANGUAGE", DEFAULT_SOURCE_LANGUAGE
            ),
            model_config=model_cfg_path,
            rag_index_path=Path(
                environ.get("RAG_INDEX_PATH", str(DEFAULT_RAG_INDEX_PATH))
            ),
            log_file=log_file_path,
            auth_cookie_name=environ.get("EDM_AUTH_COOKIE_NAME", DEFAULT_AUTH_COOKIE_NAME),
            auth_cookie_secure=_env_bool("EDM_AUTH_COOKIE_SECURE", False),
            auth_session_ttl_hours=int(
                environ.get(
                    "EDM_AUTH_SESSION_TTL_HOURS", str(DEFAULT_AUTH_SESSION_TTL_HOURS)
                )
            ),
            trusted_origins=_env_csv("EDM_TRUSTED_ORIGINS"),
            trace_log_bodies=_env_bool("EDM_TRACE_LOG_BODIES", False),
            expose_docs=_env_bool("EDM_EXPOSE_DOCS", True),
            initial_admin_username=environ.get("EDM_INITIAL_ADMIN_USERNAME") or None,
            initial_admin_email=environ.get("EDM_INITIAL_ADMIN_EMAIL") or None,
            initial_admin_password=environ.get("EDM_INITIAL_ADMIN_PASSWORD") or None,
            db_pool_size=int(environ.get("EDM_DB_POOL_SIZE", str(DEFAULT_POOL_SIZE))),
            db_max_overflow=int(environ.get("EDM_DB_MAX_OVERFLOW", str(DEFAULT_MAX_OVERFLOW))),
            job_execution_mode=(
                environ.get("EDM_JOB_EXECUTION_MODE", DEFAULT_JOB_EXECUTION_MODE).strip().lower()
                if environ.get("EDM_JOB_EXECUTION_MODE", DEFAULT_JOB_EXECUTION_MODE).strip().lower()
                in VALID_JOB_EXECUTION_MODES
                else DEFAULT_JOB_EXECUTION_MODE
            ),
            job_poll_interval_seconds=float(
                environ.get(
                    "EDM_JOB_POLL_INTERVAL_SECONDS",
                    str(DEFAULT_JOB_POLL_INTERVAL_SECONDS),
                )
            ),
            job_lease_timeout_seconds=float(
                environ.get(
                    "EDM_JOB_LEASE_TIMEOUT_SECONDS",
                    str(DEFAULT_JOB_LEASE_TIMEOUT_SECONDS),
                )
            ),
            worker_concurrency=max(
                1,
                int(environ.get("EDM_WORKER_CONCURRENCY", str(DEFAULT_WORKER_CONCURRENCY))),
            ),
        )
