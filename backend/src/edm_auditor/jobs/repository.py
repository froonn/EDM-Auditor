"""Persistence repository for the PostgreSQL/SQLite background job queue."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
import json
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from edm_auditor.database.enums import JobStatus, JobTargetType, JobType
from edm_auditor.database.models import BackgroundJob, utc_now

ACTIVE_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.QUEUED.value,
    JobStatus.RUNNING.value,
)
TERMINAL_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.COMPLETED.value,
    JobStatus.FAILED.value,
    JobStatus.CANCELLED.value,
)


class DuplicateActiveJobError(RuntimeError):
    """Raised when an active (queued or running) job already exists for the same target."""

    def __init__(self, existing_job: BackgroundJob) -> None:
        super().__init__(
            f"Active job {existing_job.id} ({existing_job.job_type}) already exists "
            f"for {existing_job.target_type}:{existing_job.target_id}"
        )
        self.existing_job = existing_job
        self.existing_job_id = existing_job.id


class JobRepository:
    """CRUD and atomic queue operations over ``background_jobs``."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def enqueue(
        self,
        *,
        job_type: JobType | str,
        target_type: JobTargetType | str,
        target_id: int,
        target_title: str = "",
        target_owner_user_id: int | None = None,
        created_by_user_id: int | None = None,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
        stage_message: str = "",
    ) -> BackgroundJob:
        """Create a new queued job or raise DuplicateActiveJobError if one is already active."""
        job_type_str = job_type.value if isinstance(job_type, JobType) else str(job_type)
        target_type_str = (
            target_type.value if isinstance(target_type, JobTargetType) else str(target_type)
        )
        now = utc_now()
        job = BackgroundJob(
            job_type=job_type_str,
            status=JobStatus.QUEUED.value,
            target_type=target_type_str,
            target_id=target_id,
            target_title=target_title[:500],
            target_owner_user_id=target_owner_user_id,
            created_by_user_id=created_by_user_id,
            payload_json=json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
            progress_current=0,
            progress_total=0,
            stage="queued",
            stage_message=stage_message[:500],
            cancel_requested=False,
            attempt=0,
            max_attempts=max(1, max_attempts),
            created_at=now,
            updated_at=now,
        )
        try:
            with self._session_factory.begin() as session:
                session.add(job)
                session.flush()
                loaded = session.scalar(
                    select(BackgroundJob)
                    .options(selectinload(BackgroundJob.created_by))
                    .where(BackgroundJob.id == job.id)
                )
                assert loaded is not None
                return loaded
        except IntegrityError as exc:
            existing = self.find_active(job_type_str, target_type_str, target_id)
            if existing is not None:
                raise DuplicateActiveJobError(existing) from exc
            raise

    def get(self, job_id: int) -> BackgroundJob | None:
        with self._session_factory() as session:
            return session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )

    def find_active(
        self,
        job_type: JobType | str,
        target_type: JobTargetType | str,
        target_id: int,
    ) -> BackgroundJob | None:
        job_type_str = job_type.value if isinstance(job_type, JobType) else str(job_type)
        target_type_str = (
            target_type.value if isinstance(target_type, JobTargetType) else str(target_type)
        )
        with self._session_factory() as session:
            return session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(
                    BackgroundJob.job_type == job_type_str,
                    BackgroundJob.target_type == target_type_str,
                    BackgroundJob.target_id == target_id,
                    BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .order_by(BackgroundJob.id.desc())
                .limit(1)
            )

    def claim_next(
        self,
        worker_id: str,
        *,
        now: datetime | None = None,
        job_types: Sequence[str] | None = None,
    ) -> BackgroundJob | None:
        """Atomically claim the oldest eligible queued job for ``worker_id``."""
        current_time = now or utc_now()
        with self._session_factory.begin() as session:
            dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
            stmt = (
                select(BackgroundJob)
                .where(
                    BackgroundJob.status == JobStatus.QUEUED.value,
                    or_(
                        BackgroundJob.next_retry_at.is_(None),
                        BackgroundJob.next_retry_at <= current_time,
                    ),
                )
                .order_by(BackgroundJob.id.asc())
                .limit(1)
            )
            if job_types:
                stmt = stmt.where(BackgroundJob.job_type.in_(list(job_types)))
            if dialect == "postgresql":
                stmt = stmt.with_for_update(skip_locked=True)

            job = session.scalar(stmt)
            if job is None:
                return None

            if dialect != "postgresql":
                # Guard against a concurrent SQLite thread claiming the same row.
                result = session.execute(
                    update(BackgroundJob)
                    .where(
                        BackgroundJob.id == job.id,
                        BackgroundJob.status == JobStatus.QUEUED.value,
                    )
                    .values(
                        status=JobStatus.RUNNING.value,
                        worker_id=worker_id,
                        attempt=BackgroundJob.attempt + 1,
                        started_at=job.started_at or current_time,
                        heartbeat_at=current_time,
                        updated_at=current_time,
                        next_retry_at=None,
                        stage="starting",
                    )
                )
                if result.rowcount == 0:
                    return None
                session.refresh(job)
                return job

            job.status = JobStatus.RUNNING.value
            job.worker_id = worker_id
            job.attempt += 1
            if job.started_at is None:
                job.started_at = current_time
            job.heartbeat_at = current_time
            job.updated_at = current_time
            job.next_retry_at = None
            job.stage = "starting"
            session.flush()
            return job

    def update_progress(
        self,
        job_id: int,
        *,
        current: int | None = None,
        total: int | None = None,
        stage: str | None = None,
        message: str | None = None,
    ) -> None:
        now = utc_now()
        values: dict[str, Any] = {
            "heartbeat_at": now,
            "updated_at": now,
        }
        if current is not None:
            values["progress_current"] = max(0, int(current))
        if total is not None:
            values["progress_total"] = max(0, int(total))
        if stage is not None:
            values["stage"] = stage[:50]
        if message is not None:
            values["stage_message"] = message[:500]
        with self._session_factory.begin() as session:
            session.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == job_id,
                    BackgroundJob.status == JobStatus.RUNNING.value,
                )
                .values(**values)
            )

    def heartbeat(self, job_id: int, worker_id: str) -> bool:
        now = utc_now()
        with self._session_factory.begin() as session:
            result = session.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == job_id,
                    BackgroundJob.status == JobStatus.RUNNING.value,
                    BackgroundJob.worker_id == worker_id,
                )
                .values(heartbeat_at=now)
            )
            return bool(result.rowcount)

    def is_cancel_requested(self, job_id: int) -> bool:
        with self._session_factory() as session:
            flag = session.scalar(
                select(BackgroundJob.cancel_requested).where(BackgroundJob.id == job_id)
            )
            return bool(flag)

    def request_cancel(self, job_id: int) -> BackgroundJob | None:
        """Cancel a queued job immediately or mark a running job for cooperative cancellation."""
        now = utc_now()
        with self._session_factory.begin() as session:
            job = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )
            if job is None:
                return None
            if job.status == JobStatus.QUEUED.value:
                job.status = JobStatus.CANCELLED.value
                job.cancel_requested = True
                job.stage = "cancelled"
                job.stage_message = "Cancelled before execution"
                job.finished_at = now
                job.updated_at = now
            elif job.status == JobStatus.RUNNING.value:
                job.cancel_requested = True
                job.stage = "cancelling"
                job.updated_at = now
            session.flush()
            return job

    def complete(
        self,
        job_id: int,
        *,
        result: dict[str, Any] | None = None,
        stage: str = "completed",
        message: str = "",
    ) -> BackgroundJob | None:
        now = utc_now()
        with self._session_factory.begin() as session:
            job = session.get(BackgroundJob, job_id)
            if job is None:
                return None
            job.status = JobStatus.COMPLETED.value
            if result is not None:
                job.result_json = json.dumps(result, ensure_ascii=False, sort_keys=True)
            if job.progress_total > 0:
                job.progress_current = job.progress_total
            job.stage = stage[:50]
            if message:
                job.stage_message = message[:500]
            job.error_code = None
            job.error_message = None
            job.finished_at = now
            job.updated_at = now
            session.flush()
            return job

    def fail(
        self,
        job_id: int,
        *,
        error_code: str,
        error_message: str,
        result: dict[str, Any] | None = None,
        stage: str = "failed",
    ) -> BackgroundJob | None:
        now = utc_now()
        with self._session_factory.begin() as session:
            job = session.get(BackgroundJob, job_id)
            if job is None:
                return None
            job.status = JobStatus.FAILED.value
            job.error_code = error_code[:64]
            job.error_message = error_message[:4000]
            if result is not None:
                job.result_json = json.dumps(result, ensure_ascii=False, sort_keys=True)
            job.stage = stage[:50]
            job.stage_message = error_message[:500]
            job.finished_at = now
            job.updated_at = now
            session.flush()
            return job

    def mark_cancelled(
        self,
        job_id: int,
        *,
        result: dict[str, Any] | None = None,
        message: str = "Cancelled by user",
    ) -> BackgroundJob | None:
        now = utc_now()
        with self._session_factory.begin() as session:
            job = session.get(BackgroundJob, job_id)
            if job is None:
                return None
            job.status = JobStatus.CANCELLED.value
            job.cancel_requested = True
            if result is not None:
                job.result_json = json.dumps(result, ensure_ascii=False, sort_keys=True)
            job.stage = "cancelled"
            job.stage_message = message[:500]
            job.finished_at = now
            job.updated_at = now
            session.flush()
            return job

    def recover_stale_jobs(
        self,
        *,
        lease_timeout_seconds: float = 120.0,
        now: datetime | None = None,
        on_stale_terminal: Callable[[BackgroundJob], None] | None = None,
    ) -> list[BackgroundJob]:
        """Recover running jobs whose worker heartbeat expired."""
        current_time = now or utc_now()
        cutoff = current_time - timedelta(seconds=lease_timeout_seconds)
        recovered: list[BackgroundJob] = []
        terminal_jobs: list[BackgroundJob] = []
        with self._session_factory.begin() as session:
            stmt = select(BackgroundJob).where(
                BackgroundJob.status == JobStatus.RUNNING.value,
                or_(
                    BackgroundJob.heartbeat_at < cutoff,
                    (BackgroundJob.heartbeat_at.is_(None) & (BackgroundJob.started_at < cutoff)),
                ),
            )
            dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
            if dialect == "postgresql":
                stmt = stmt.with_for_update(skip_locked=True)
            stale_jobs = list(session.scalars(stmt).all())
            for job in stale_jobs:
                if job.cancel_requested:
                    job.status = JobStatus.CANCELLED.value
                    job.stage = "cancelled"
                    job.stage_message = "Cancelled after worker interruption"
                    job.finished_at = current_time
                    job.worker_id = None
                    job.updated_at = current_time
                    terminal_jobs.append(job)
                elif job.attempt < job.max_attempts:
                    job.status = JobStatus.QUEUED.value
                    job.worker_id = None
                    job.heartbeat_at = None
                    job.stage = "queued"
                    job.stage_message = (
                        f"Re-queued after worker interruption (attempt {job.attempt}/{job.max_attempts})"
                    )
                    job.updated_at = current_time
                else:
                    job.status = JobStatus.FAILED.value
                    job.worker_id = None
                    job.stage = "failed"
                    job.error_code = "worker_interrupted"
                    job.error_message = "Background worker stopped before the job finished"
                    job.stage_message = job.error_message
                    job.finished_at = current_time
                    job.updated_at = current_time
                    terminal_jobs.append(job)
                recovered.append(job)
            session.flush()

        if on_stale_terminal is not None:
            for job in terminal_jobs:
                on_stale_terminal(job)
        return recovered

    def count_active(self) -> int:
        with self._session_factory() as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(BackgroundJob)
                    .where(BackgroundJob.status.in_(ACTIVE_JOB_STATUSES))
                )
                or 0
            )


def parse_job_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
