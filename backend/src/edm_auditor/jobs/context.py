"""Execution context and cooperative cancellation primitives for background jobs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import time
from typing import Protocol


class JobCancelledError(Exception):
    """Raised inside a job handler when cancellation has been requested."""

    def __init__(self, message: str = "Job was cancelled", *, result: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.result = result


class JobProgressSink(Protocol):
    """Persistence operations exposed to a running JobContext."""

    def update_progress(
        self,
        job_id: int,
        *,
        current: int | None = None,
        total: int | None = None,
        stage: str | None = None,
        message: str | None = None,
    ) -> None: ...

    def is_cancel_requested(self, job_id: int) -> bool: ...


class JobContext:
    """Handle passed to job handlers for progress updates and cooperative cancellation."""

    def __init__(
        self,
        job_id: int,
        sink: JobProgressSink,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        poll_slice_seconds: float = 0.25,
    ) -> None:
        self.job_id = job_id
        self._sink = sink
        self._sleep_fn = sleep_fn
        self._poll_slice = max(0.05, poll_slice_seconds)
        self._last_stage: str | None = None

    def report_progress(
        self,
        *,
        current: int | None = None,
        total: int | None = None,
        stage: str | None = None,
        message: str | None = None,
    ) -> None:
        if stage is not None and stage != "rate_limit_wait":
            self._last_stage = stage
        self._sink.update_progress(
            self.job_id,
            current=current,
            total=total,
            stage=stage,
            message=message,
        )

    def report_wait(self, message: str) -> None:
        """Report a temporary rate-limit or retry backoff wait without losing counters."""
        self._sink.update_progress(
            self.job_id,
            stage="rate_limit_wait",
            message=message,
        )

    def restore_stage(self, message: str = "") -> None:
        if self._last_stage is not None:
            self._sink.update_progress(
                self.job_id,
                stage=self._last_stage,
                message=message,
            )

    def is_cancel_requested(self) -> bool:
        return self._sink.is_cancel_requested(self.job_id)

    def check_cancelled(self) -> None:
        if self.is_cancel_requested():
            raise JobCancelledError()

    def sleep(self, seconds: float) -> None:
        """Sleep up to ``seconds``, checking for cancellation at short intervals."""
        sleep_or_cancel(
            seconds,
            cancel_check=self.is_cancel_requested,
            sleep_fn=self._sleep_fn,
            slice_seconds=self._poll_slice,
        )


def sleep_or_cancel(
    seconds: float,
    *,
    cancel_check: Callable[[], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    slice_seconds: float = 0.25,
) -> None:
    """Sleep in short slices so cooperative cancellation interrupts long waits promptly."""
    if seconds <= 0:
        if cancel_check is not None and cancel_check():
            raise JobCancelledError()
        return
    if cancel_check is None:
        sleep_fn(seconds)
        return
    remaining = float(seconds)
    step = max(0.01, float(slice_seconds))
    while remaining > 0:
        if cancel_check():
            raise JobCancelledError()
        chunk = min(remaining, step)
        sleep_fn(chunk)
        remaining -= chunk
    if cancel_check():
        raise JobCancelledError()


_CURRENT_JOB_CONTEXT: ContextVar[JobContext | None] = ContextVar(
    "edm_current_job_context", default=None
)


def current_job_context() -> JobContext | None:
    """Return the active JobContext for the current execution thread/task, if any."""
    return _CURRENT_JOB_CONTEXT.get()


@contextmanager
def bind_job_context(context: JobContext | None) -> Iterator[JobContext | None]:
    """Bind ``context`` for the duration of a job execution."""
    token = _CURRENT_JOB_CONTEXT.set(context)
    try:
        yield context
    finally:
        _CURRENT_JOB_CONTEXT.reset(token)
