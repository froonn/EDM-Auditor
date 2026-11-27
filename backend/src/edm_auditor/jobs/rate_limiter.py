"""Cross-worker RPM rate limiter backed by PostgreSQL with in-memory SQLite fallback."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
import threading
import time

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from edm_auditor.database.models import ProviderRateLimit, utc_now

from .context import JobContext, current_job_context, sleep_or_cancel


class ProviderRateLimiter:
    """Coordinate outbound LLM/embedding requests across workers using leaky-bucket slots."""

    def __init__(
        self,
        session_factory: Callable[[], Session] | None = None,
        *,
        clock: Callable[[], datetime] = utc_now,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._memory_next: dict[str, datetime] = {}

    def _use_database(self) -> bool:
        if self._session_factory is None:
            return False
        bind = getattr(self._session_factory, "kw", {}).get("bind")
        if bind is not None:
            return bind.dialect.name == "postgresql"
        return False

    def acquire(
        self,
        provider_key: str,
        requests_per_minute: float,
        *,
        context: JobContext | None = None,
    ) -> float:
        """Reserve the next request slot and sleep (interruptibly) until it becomes available.

        Returns the number of seconds waited.
        """
        ctx = context if context is not None else current_job_context()
        if ctx is not None:
            ctx.check_cancelled()
        if requests_per_minute <= 0:
            return 0.0

        interval = timedelta(seconds=60.0 / float(requests_per_minute))
        wait_seconds = self._reserve_slot(provider_key, interval)
        if wait_seconds <= 0:
            return 0.0

        if ctx is not None and wait_seconds >= 1.0:
            ctx.report_wait(
                f"Ожидание квоты провайдера ({provider_key}): {wait_seconds:.1f} с"
            )
        sleep_or_cancel(
            wait_seconds,
            cancel_check=(ctx.is_cancel_requested if ctx is not None else None),
            sleep_fn=self._sleep_fn,
        )
        if ctx is not None and wait_seconds >= 1.0:
            ctx.restore_stage()
        return wait_seconds

    def penalize(self, provider_key: str, cooldown_seconds: float) -> None:
        """Push the next available slot forward after receiving HTTP 429 / Retry-After."""
        if cooldown_seconds <= 0:
            return
        now = self._clock()
        target = now + timedelta(seconds=float(cooldown_seconds))
        if self._use_database():
            assert self._session_factory is not None
            with self._session_factory.begin() as session:
                session.execute(
                    pg_insert(ProviderRateLimit)
                    .values(
                        provider_key=provider_key[:150],
                        next_available_at=target,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=["provider_key"])
                )
                row = session.scalar(
                    select(ProviderRateLimit)
                    .where(ProviderRateLimit.provider_key == provider_key[:150])
                    .with_for_update()
                )
                if row is not None and row.next_available_at < target:
                    row.next_available_at = target
                    row.updated_at = now
            return

        with self._lock:
            existing = self._memory_next.get(provider_key)
            if existing is None or existing < target:
                self._memory_next[provider_key] = target

    def _reserve_slot(self, provider_key: str, interval: timedelta) -> float:
        now = self._clock()
        if self._use_database():
            assert self._session_factory is not None
            key = provider_key[:150]
            with self._session_factory.begin() as session:
                session.execute(
                    pg_insert(ProviderRateLimit)
                    .values(
                        provider_key=key,
                        next_available_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=["provider_key"])
                )
                row = session.scalar(
                    select(ProviderRateLimit)
                    .where(ProviderRateLimit.provider_key == key)
                    .with_for_update()
                )
                assert row is not None
                scheduled = max(now, row.next_available_at)
                row.next_available_at = scheduled + interval
                row.updated_at = now
            return max(0.0, (scheduled - now).total_seconds())

        with self._lock:
            existing = self._memory_next.get(provider_key, now)
            scheduled = max(now, existing)
            self._memory_next[provider_key] = scheduled + interval
            return max(0.0, (scheduled - now).total_seconds())


_CURRENT_RATE_LIMITER: ContextVar[ProviderRateLimiter | None] = ContextVar(
    "edm_current_rate_limiter", default=None
)


def current_rate_limiter() -> ProviderRateLimiter | None:
    return _CURRENT_RATE_LIMITER.get()


@contextmanager
def bind_rate_limiter(limiter: ProviderRateLimiter | None):
    token = _CURRENT_RATE_LIMITER.set(limiter)
    try:
        yield limiter
    finally:
        _CURRENT_RATE_LIMITER.reset(token)
