"""Background job worker supporting standalone process, embedded thread, and run_once."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
import signal
import socket
import threading
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from edm_auditor.database.models import BackgroundJob

from .context import JobCancelledError, JobContext, bind_job_context
from .rate_limiter import ProviderRateLimiter, bind_rate_limiter
from .repository import JobRepository, parse_job_json

logger = logging.getLogger("edm_auditor.jobs.worker")

JobHandler = Callable[[BackgroundJob, dict[str, Any], JobContext], dict[str, Any] | None]
ErrorMapper = Callable[[Exception], tuple[str, str]]


def default_error_mapper(exc: Exception) -> tuple[str, str]:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.strip():
        return code[:64], str(exc) or type(exc).__name__
    return "job_failed", str(exc) or type(exc).__name__


class JobWorker:
    """Claims queued jobs from JobRepository, runs handlers, and maintains heartbeats."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        handlers: dict[str, JobHandler],
        *,
        rate_limiter: ProviderRateLimiter | None = None,
        worker_id: str | None = None,
        poll_interval_seconds: float = 1.0,
        lease_timeout_seconds: float = 120.0,
        heartbeat_interval_seconds: float = 15.0,
        error_mapper: ErrorMapper = default_error_mapper,
        on_stale_terminal: Callable[[BackgroundJob], None] | None = None,
    ) -> None:
        self._repository = JobRepository(session_factory)
        self._handlers = dict(handlers)
        self._rate_limiter = rate_limiter or ProviderRateLimiter(session_factory)
        self._worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"
        self._poll_interval = max(0.05, poll_interval_seconds)
        self._lease_timeout = max(5.0, lease_timeout_seconds)
        self._heartbeat_interval = max(0.5, heartbeat_interval_seconds)
        self._error_mapper = error_mapper
        self._on_stale_terminal = on_stale_terminal
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def repository(self) -> JobRepository:
        return self._repository

    def recover_stale(self) -> list[BackgroundJob]:
        return self._repository.recover_stale_jobs(
            lease_timeout_seconds=self._lease_timeout,
            on_stale_terminal=self._on_stale_terminal,
        )

    def run_once(self) -> bool:
        """Claim and execute at most one queued job. Returns True if a job was processed."""
        job = self._repository.claim_next(
            self._worker_id,
            job_types=tuple(self._handlers.keys()),
        )
        if job is None:
            return False
        self._execute(job)
        return True

    def _execute(self, job: BackgroundJob) -> None:
        handler = self._handlers.get(job.job_type)
        if handler is None:
            self._repository.fail(
                job.id,
                error_code="unknown_job_type",
                error_message=f"No handler registered for job type {job.job_type!r}",
            )
            return

        payload = parse_job_json(job.payload_json)
        context = JobContext(job.id, self._repository)
        hb_stop = threading.Event()

        def _heartbeat_loop() -> None:
            while not hb_stop.wait(self._heartbeat_interval):
                try:
                    if not self._repository.heartbeat(job.id, self._worker_id):
                        return
                except Exception:
                    logger.debug("Heartbeat failed for job %s", job.id, exc_info=True)

        hb_thread = threading.Thread(
            target=_heartbeat_loop,
            name=f"job-hb-{job.id}",
            daemon=True,
        )
        hb_thread.start()
        try:
            logger.info(
                "Worker %s starting job %s (%s on %s:%s)",
                self._worker_id,
                job.id,
                job.job_type,
                job.target_type,
                job.target_id,
            )
            with bind_rate_limiter(self._rate_limiter), bind_job_context(context):
                context.check_cancelled()
                result = handler(job, payload, context)
            if context.is_cancel_requested():
                self._repository.mark_cancelled(job.id, result=result)
                logger.info("Worker %s cancelled job %s after completion check", self._worker_id, job.id)
                return
            self._repository.complete(job.id, result=result)
            logger.info("Worker %s completed job %s", self._worker_id, job.id)
        except JobCancelledError as exc:
            self._repository.mark_cancelled(
                job.id,
                result=exc.result,
                message=str(exc) or "Cancelled by user",
            )
            logger.info("Worker %s cancelled job %s", self._worker_id, job.id)
        except Exception as exc:
            error_code, error_message = self._error_mapper(exc)
            logger.exception("Worker %s failed job %s (%s)", self._worker_id, job.id, error_code)
            self._repository.fail(
                job.id,
                error_code=error_code,
                error_message=error_message,
            )
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)

    def start(self) -> None:
        """Start the worker loop in a background daemon thread (embedded mode)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self.run_loop,
            name=f"edm-job-worker-{self._worker_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def run_loop(self) -> None:
        """Poll for jobs until stop() is called."""
        recovery_interval = max(10.0, self._lease_timeout / 4.0)
        elapsed_since_recovery = recovery_interval
        while not self._stop_event.is_set():
            try:
                if elapsed_since_recovery >= recovery_interval:
                    recovered = self.recover_stale()
                    if recovered:
                        logger.warning(
                            "Worker %s recovered %d stale job(s)",
                            self._worker_id,
                            len(recovered),
                        )
                    elapsed_since_recovery = 0.0
                worked = self.run_once()
                if worked:
                    continue
            except Exception:
                logger.exception("Unexpected error in worker loop %s", self._worker_id)
            self._stop_event.wait(self._poll_interval)
            elapsed_since_recovery += self._poll_interval

    def run_forever_with_signals(self) -> None:
        """Run in foreground and shut down cleanly on SIGTERM/SIGINT."""

        def _handle_signal(signum: int, _frame: Any) -> None:
            logger.info("Worker %s received signal %s; stopping", self._worker_id, signum)
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        self.run_loop()


def main() -> None:
    """Standalone CLI entrypoint: ``python -m edm_auditor.jobs.worker``."""
    from edm_auditor.api.config import ApiSettings
    from edm_auditor.database import Base, create_engine_for, create_session_factory
    from edm_auditor.jobs.handlers import (
        build_standalone_handlers,
        map_job_error,
        reset_target_after_terminal_interrupt,
    )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    config = ApiSettings.from_env()
    engine = create_engine_for(
        config.database_url,
        pool_size=config.db_pool_size,
        max_overflow=config.db_max_overflow,
    )
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    handlers = build_standalone_handlers(config, session_factory, engine)
    rate_limiter = ProviderRateLimiter(session_factory)
    concurrency = max(1, config.worker_concurrency)
    workers = [
        JobWorker(
            session_factory,
            handlers,
            rate_limiter=rate_limiter,
            worker_id=f"{socket.gethostname()}-{os.getpid()}-w{index + 1}",
            poll_interval_seconds=config.job_poll_interval_seconds,
            lease_timeout_seconds=config.job_lease_timeout_seconds,
            error_mapper=map_job_error,
            on_stale_terminal=lambda job: reset_target_after_terminal_interrupt(
                session_factory, job
            ),
        )
        for index in range(concurrency)
    ]

    logger.info(
        "Starting EDM-Auditor job worker (concurrency=%d, poll=%.2fs, lease=%.0fs)",
        concurrency,
        config.job_poll_interval_seconds,
        config.job_lease_timeout_seconds,
    )
    try:
        if len(workers) == 1:
            workers[0].run_forever_with_signals()
        else:
            stop_all = threading.Event()

            def _stop_signal(signum: int, _frame: Any) -> None:
                logger.info("Received signal %s; stopping %d workers", signum, len(workers))
                stop_all.set()
                for w in workers:
                    w._stop_event.set()

            signal.signal(signal.SIGTERM, _stop_signal)
            signal.signal(signal.SIGINT, _stop_signal)
            for w in workers:
                w.start()
            while not stop_all.wait(0.5):
                pass
            for w in workers:
                w.stop(timeout=10.0)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
