"""Database configuration."""

from dataclasses import dataclass
import os
from pathlib import Path

from .connection import normalize_database_url


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    """Settings used to build a SQLAlchemy database URL."""

    path: Path = Path("data/edm_auditor.sqlite3")
    database_url: str | None = None

    @property
    def url(self) -> str:
        if self.database_url:
            return normalize_database_url(self.database_url)
        return f"sqlite:///{self.path}"

    @classmethod
    def from_env(cls) -> "DatabaseSettings":
        env_url = os.getenv("EDM_DATABASE_URL", "").strip()
        if env_url:
            return cls(database_url=normalize_database_url(env_url))
        return cls(path=Path(os.getenv("EDM_DATABASE_PATH", "data/edm_auditor.sqlite3")))
