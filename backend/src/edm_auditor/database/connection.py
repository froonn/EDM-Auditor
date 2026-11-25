"""SQLAlchemy engine and session setup for SQLite and PostgreSQL."""

from collections.abc import Callable
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

DEFAULT_POOL_SIZE = 5
DEFAULT_MAX_OVERFLOW = 10
DEFAULT_POOL_RECYCLE = 1800


def normalize_database_url(url: str) -> str:
    """Ensure bare PostgreSQL URLs use the psycopg v3 SQLAlchemy dialect."""
    cleaned = url.strip()
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned.removeprefix("postgres://")
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned.removeprefix("postgresql://")
    return cleaned


def is_sqlite_url(url: str) -> bool:
    return normalize_database_url(url).startswith("sqlite")


def is_postgresql_url(url: str) -> bool:
    return normalize_database_url(url).startswith("postgresql")


def create_engine_for(
    url: str,
    *,
    echo: bool = False,
    pool_size: int = DEFAULT_POOL_SIZE,
    max_overflow: int = DEFAULT_MAX_OVERFLOW,
    pool_recycle: int = DEFAULT_POOL_RECYCLE,
) -> Engine:
    """Create a SQLAlchemy engine configured for SQLite or PostgreSQL."""
    normalized = normalize_database_url(url)

    if normalized.startswith("sqlite"):
        if normalized.startswith("sqlite:///"):
            database_path = normalized.removeprefix("sqlite:///")
            if database_path and database_path != ":memory:":
                Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            normalized,
            echo=echo,
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_connection: object, _: object) -> None:
            cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

        return engine

    engine = create_engine(
        normalized,
        echo=echo,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=pool_recycle,
    )

    if normalized.startswith("postgresql"):
        try:
            from pgvector.psycopg import register_vector
        except ImportError:
            register_vector = None  # type: ignore[assignment]

        if register_vector is not None:
            @event.listens_for(engine, "connect")
            def _register_pgvector(dbapi_connection: object, _: object) -> None:
                # Extension may not exist yet before Alembic runs migration 0014.
                try:
                    register_vector(dbapi_connection)
                except Exception:
                    pass

    return engine


def create_session_factory(engine: Engine) -> Callable[[], Session]:
    """Return a session factory bound to ``engine``."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def ensure_sqlite_parent(path: Path) -> None:
    """Create the parent directory for a file-backed SQLite database."""
    path.parent.mkdir(parents=True, exist_ok=True)
