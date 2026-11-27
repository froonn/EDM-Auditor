"""Unit tests for the background job repository and worker."""

from __future__ import annotations

from datetime import timedelta
import threading
import time

import pytest

from edm_auditor.database import Base, create_engine_for, create_session_factory
from edm_auditor.database.enums import JobStatus, JobTargetType, JobType
from edm_auditor.database.models import BackgroundJob, utc_now
from edm_auditor.jobs import (
    DuplicateActiveJobError,
    JobCancelledError,
    JobContext,
    JobRepository,
    JobWorker,
    current_job_context,
    parse_job_json,
)


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine_for(f"sqlite:///{tmp_path / 'jobs.sqlite3'}")
    Base.metadata.create_all(engine)
    yield create_session_factory(engine)
    engine.dispose()


def test_enqueue_duplicate_active_protection_and_re_enqueue_after_complete(session_factory):
    repo = JobRepository(session_factory)
    first = repo.enqueue(
        job_type=JobType.LEGAL_ACT_EXTRACT,
        target_type=JobTargetType.LEGAL_ACT,
        target_id=42,
        target_title="Labour Code",
        payload={"only_failed": False},
    )
    assert first.status == JobStatus.QUEUED.value
    assert parse_job_json(first.payload_json) == {"only_failed": False}

    with pytest.raises(DuplicateActiveJobError) as exc_info:
        repo.enqueue(
            job_type=JobType.LEGAL_ACT_EXTRACT,
            target_type=JobTargetType.LEGAL_ACT,
            target_id=42,
            target_title="Labour Code",
        )
    assert exc_info.value.existing_job_id == first.id

    # Different target or different job type is allowed concurrently.
    other = repo.enqueue(
        job_type=JobType.DOCUMENT_AUDIT,
        target_type=JobTargetType.DOCUMENT,
        target_id=42,
        target_title="Contract",
    )
    assert other.id != first.id

    claimed = repo.claim_next("worker-1")
    assert claimed is not None
    assert claimed.id == first.id
    assert claimed.status == JobStatus.RUNNING.value
    assert claimed.attempt == 1

    repo.complete(first.id, result={"rules_accepted": 12})
    finished = repo.get(first.id)
    assert finished is not None
    assert finished.status == JobStatus.COMPLETED.value
    assert parse_job_json(finished.result_json) == {"rules_accepted": 12}

    # Once completed, the same target can be enqueued again.
    second = repo.enqueue(
        job_type=JobType.LEGAL_ACT_EXTRACT,
        target_type=JobTargetType.LEGAL_ACT,
        target_id=42,
        target_title="Labour Code",
    )
    assert second.id != first.id


def test_cancel_queued_job_immediately(session_factory):
    repo = JobRepository(session_factory)
    job = repo.enqueue(
        job_type=JobType.DOCUMENT_AUDIT,
        target_type=JobTargetType.DOCUMENT,
        target_id=7,
        target_title="Agreement",
    )
    cancelled = repo.request_cancel(job.id)
    assert cancelled is not None
    assert cancelled.status == JobStatus.CANCELLED.value
    assert cancelled.cancel_requested is True
    assert cancelled.finished_at is not None
    assert repo.claim_next("worker-1") is None


def test_worker_executes_progress_and_binds_context(session_factory):
    repo = JobRepository(session_factory)
    job = repo.enqueue(
        job_type=JobType.LEGAL_ACT_EXTRACT,
        target_type=JobTargetType.LEGAL_ACT,
        target_id=10,
        target_title="Act 10",
        payload={"chunks": 3},
    )
    observed: list[tuple[int, int]] = []

    def handler(_job: BackgroundJob, payload: dict[str, object], ctx: JobContext):
        assert current_job_context() is ctx
        total = int(payload["chunks"])
        for idx in range(1, total + 1):
            ctx.check_cancelled()
            ctx.report_progress(current=idx, total=total, stage="extracting_chunks", message=f"chunk {idx}")
            observed.append((idx, total))
        return {"processed": total}

    worker = JobWorker(session_factory, {JobType.LEGAL_ACT_EXTRACT.value: handler})
    assert worker.run_once() is True
    assert worker.run_once() is False
    assert observed == [(1, 3), (2, 3), (3, 3)]

    done = repo.get(job.id)
    assert done is not None
    assert done.status == JobStatus.COMPLETED.value
    assert done.progress_current == 3
    assert done.progress_total == 3
    assert parse_job_json(done.result_json) == {"processed": 3}


def test_worker_cooperative_cancel_interrupts_sleep(session_factory):
    repo = JobRepository(session_factory)
    job = repo.enqueue(
        job_type=JobType.LEGAL_ACT_EXTRACT,
        target_type=JobTargetType.LEGAL_ACT,
        target_id=99,
        target_title="Huge Code",
    )
    started = threading.Event()

    def handler(_job: BackgroundJob, _payload: dict[str, object], ctx: JobContext):
        ctx.report_progress(current=1, total=50, stage="extracting_chunks", message="chunk 1")
        started.set()
        try:
            ctx.sleep(10.0)
        except JobCancelledError as exc:
            raise JobCancelledError("Cancelled at chunk 1", result={"chunks_done": 1}) from exc
        return {"chunks_done": 50}

    worker = JobWorker(session_factory, {JobType.LEGAL_ACT_EXTRACT.value: handler})
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    assert started.wait(timeout=3.0)

    t0 = time.monotonic()
    repo.request_cancel(job.id)
    thread.join(timeout=3.0)
    elapsed = time.monotonic() - t0

    assert not thread.is_alive()
    assert elapsed < 2.0
    final = repo.get(job.id)
    assert final is not None
    assert final.status == JobStatus.CANCELLED.value
    assert parse_job_json(final.result_json) == {"chunks_done": 1}


def test_recover_stale_jobs_requeues_then_fails_with_callback(session_factory):
    repo = JobRepository(session_factory)
    job = repo.enqueue(
        job_type=JobType.DOCUMENT_AUDIT,
        target_type=JobTargetType.DOCUMENT,
        target_id=5,
        target_title="Stale Doc",
        max_attempts=2,
    )
    claimed = repo.claim_next("dead-worker")
    assert claimed is not None
    assert claimed.attempt == 1

    future = utc_now() + timedelta(seconds=300)
    terminal_ids: list[int] = []
    recovered = repo.recover_stale_jobs(
        lease_timeout_seconds=120,
        now=future,
        on_stale_terminal=lambda j: terminal_ids.append(j.id),
    )
    assert len(recovered) == 1
    assert terminal_ids == []
    requeued = repo.get(job.id)
    assert requeued is not None
    assert requeued.status == JobStatus.QUEUED.value

    # Claim second (final) attempt, then let lease expire again -> marked failed.
    claimed2 = repo.claim_next("dead-worker-2", now=future)
    assert claimed2 is not None
    assert claimed2.attempt == 2
    recovered2 = repo.recover_stale_jobs(
        lease_timeout_seconds=120,
        now=future + timedelta(seconds=300),
        on_stale_terminal=lambda j: terminal_ids.append(j.id),
    )
    assert len(recovered2) == 1
    assert terminal_ids == [job.id]
    failed = repo.get(job.id)
    assert failed is not None
    assert failed.status == JobStatus.FAILED.value
    assert failed.error_code == "worker_interrupted"
