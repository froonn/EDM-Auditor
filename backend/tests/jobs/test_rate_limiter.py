"""Unit tests for ProviderRateLimiter pacing, cooldown penalties, and cancellation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from edm_auditor.jobs.context import JobCancelledError, JobContext
from edm_auditor.jobs.rate_limiter import ProviderRateLimiter


class _FakeSink:
    def __init__(self, *, cancel_after_calls: int | None = None) -> None:
        self.events: list[tuple[str | None, str | None]] = []
        self._cancel_after = cancel_after_calls
        self._checks = 0

    def update_progress(self, job_id, *, current=None, total=None, stage=None, message=None):
        self.events.append((stage, message))

    def is_cancel_requested(self, job_id) -> bool:
        self._checks += 1
        return self._cancel_after is not None and self._checks >= self._cancel_after


def test_rate_limiter_paces_requests_and_applies_penalize():
    now = [datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)]
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] = now[0] + timedelta(seconds=seconds)

    limiter = ProviderRateLimiter(clock=lambda: now[0], sleep_fn=fake_sleep)
    sink = _FakeSink()
    ctx = JobContext(1, sink, sleep_fn=fake_sleep)
    ctx.report_progress(current=1, total=5, stage="extracting_chunks", message="chunk 1")

    # 30 RPM -> 2.0s spacing. First call does not wait.
    assert limiter.acquire("google:gemini", 30.0, context=ctx) == 0.0
    assert slept == []

    # Second immediate call waits 2.0s and reports rate_limit_wait then restores stage.
    waited = limiter.acquire("google:gemini", 30.0, context=ctx)
    assert waited == pytest.approx(2.0, abs=1e-6)
    assert sum(slept) == pytest.approx(2.0, abs=1e-6)
    assert any(stage == "rate_limit_wait" for stage, _ in sink.events)
    assert sink.events[-1][0] == "extracting_chunks"

    # Penalize with 10s cooldown -> next acquire waits 10s.
    slept.clear()
    limiter.penalize("google:gemini", 10.0)
    waited2 = limiter.acquire("google:gemini", 30.0, context=ctx)
    assert waited2 == pytest.approx(10.0, abs=1e-6)
    assert sum(slept) == pytest.approx(10.0, abs=1e-6)


def test_rate_limiter_respects_cancellation_during_wait():
    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
    limiter = ProviderRateLimiter(clock=lambda: now, sleep_fn=lambda _s: None)
    limiter.penalize("google:gemini", 30.0)

    sink = _FakeSink(cancel_after_calls=2)
    ctx = JobContext(7, sink, sleep_fn=lambda _s: None)

    with pytest.raises(JobCancelledError):
        limiter.acquire("google:gemini", 15.0, context=ctx)
