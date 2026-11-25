"""Sliding-window rate limiters for login attempts (in-memory and DB-backed)."""

from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from threading import Lock
import time

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from edm_auditor.database.models import AuthAuditLog, User, utc_now

from .audit_log import AuthAuditAction
from .errors import LoginRateLimitedError


class LoginRateLimiter:
    """In-memory rate limiter per (client_ip, normalized_username) key."""

    def __init__(
        self,
        *,
        max_attempts: int = 10,
        window_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._clock = clock
        self._lock = Lock()
        self._attempts: dict[tuple[str, str], deque[float]] = {}

    @staticmethod
    def _key(ip_address: str | None, username: str) -> tuple[str, str]:
        return ((ip_address or "unknown").strip(), username.strip().lower())

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self._window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check(self, ip_address: str | None, username: str) -> None:
        key = self._key(ip_address, username)
        now = self._clock()
        with self._lock:
            bucket = self._attempts.get(key)
            if not bucket:
                return
            self._prune(bucket, now)
            if not bucket:
                self._attempts.pop(key, None)
                return
            if len(bucket) >= self._max_attempts:
                raise LoginRateLimitedError(
                    "Too many failed login attempts. Please try again later."
                )

    def record_failure(self, ip_address: str | None, username: str) -> None:
        key = self._key(ip_address, username)
        now = self._clock()
        with self._lock:
            bucket = self._attempts.setdefault(key, deque())
            self._prune(bucket, now)
            bucket.append(now)

    def reset(self, ip_address: str | None, username: str) -> None:
        key = self._key(ip_address, username)
        with self._lock:
            self._attempts.pop(key, None)


class DbLoginRateLimiter:
    """Database-backed sliding-window rate limiter shared across all API workers.

    Uses ``auth_audit_log`` rows recorded by ``authenticate_user`` so multiple Uvicorn
    workers share one consistent failure counter per ``(ip_address, identifier)``.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        max_attempts: int = 10,
        window_seconds: float = 300.0,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self._session_factory = session_factory
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._now_fn = now_fn

    def check(self, ip_address: str | None, username: str) -> None:
        norm_ip = ip_address.strip()[:64] if ip_address and ip_address.strip() else None
        norm_user = username.strip().lower()
        cutoff = self._now_fn() - timedelta(seconds=self._window_seconds)

        ip_filter = (
            AuthAuditLog.ip_address.is_(None)
            if norm_ip is None
            else (AuthAuditLog.ip_address == norm_ip)
        )

        with self._session_factory() as session:
            user_id = session.scalar(
                select(User.id).where(
                    or_(
                        func.lower(User.username) == norm_user,
                        func.lower(User.email) == norm_user,
                    )
                )
            )
            identity_match = func.lower(AuthAuditLog.actor_username) == norm_user
            if user_id is not None:
                identity_match = or_(identity_match, AuthAuditLog.actor_user_id == user_id)

            last_success = session.scalar(
                select(func.max(AuthAuditLog.created_at)).where(
                    AuthAuditLog.action == AuthAuditAction.LOGIN_SUCCESS.value,
                    AuthAuditLog.created_at >= cutoff,
                    ip_filter,
                    identity_match,
                )
            )
            effective_since = last_success if last_success is not None and last_success > cutoff else cutoff

            failure_count = session.scalar(
                select(func.count(AuthAuditLog.id)).where(
                    AuthAuditLog.action == AuthAuditAction.LOGIN_FAILED.value,
                    AuthAuditLog.created_at > effective_since,
                    ip_filter,
                    identity_match,
                )
            )
        if int(failure_count or 0) >= self._max_attempts:
            raise LoginRateLimitedError(
                "Too many failed login attempts. Please try again later."
            )

    def record_failure(self, ip_address: str | None, username: str) -> None:
        # Already persisted in auth_audit_log by authenticate_user().
        return

    def reset(self, ip_address: str | None, username: str) -> None:
        # Already persisted as LOGIN_SUCCESS in auth_audit_log by authenticate_user().
        return
