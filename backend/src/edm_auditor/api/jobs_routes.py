"""FastAPI router for background jobs list, status, SSE progress stream, cancel, and retry."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from edm_auditor.auth.dependencies import (
    AuthContext,
    get_auth_context,
    require_any_permission,
)
from edm_auditor.auth.permissions import Permission
from edm_auditor.database.enums import DocumentStatus, JobStatus, JobTargetType, JobType
from edm_auditor.database.models import BackgroundJob, Document, LegalAct
from edm_auditor.jobs.handlers import reset_target_after_terminal_interrupt
from edm_auditor.jobs.repository import (
    ACTIVE_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    JobRepository,
    parse_job_json,
)

from .errors import ApiError
from .schemas import JobResponse, JobRetryRequest


def _is_job_admin(auth: AuthContext) -> bool:
    return bool(auth.user.is_super_admin or Permission.USERS_MANAGE in auth.permissions)


def _can_view_job(session: Session, job: BackgroundJob, auth: AuthContext) -> bool:
    if job.target_type == JobTargetType.DOCUMENT.value:
        if Permission.REPORTS_READ not in auth.permissions:
            return False
        if Permission.DOCUMENTS_READ_ALL in auth.permissions:
            return True
        doc = session.get(Document, job.target_id)
        if doc is not None:
            return doc.user_id is not None and doc.user_id == auth.user.id
        return (
            job.target_owner_user_id == auth.user.id
            or job.created_by_user_id == auth.user.id
        )
    if job.target_type == JobTargetType.LEGAL_ACT.value:
        return bool(
            Permission.LEGAL_ACTS_READ in auth.permissions
            or Permission.AUDIT_RUN in auth.permissions
        )
    return False


def _has_operation_permission(session: Session, job: BackgroundJob, auth: AuthContext) -> bool:
    if job.target_type == JobTargetType.DOCUMENT.value:
        return Permission.AUDIT_RUN in auth.permissions and _can_view_job(session, job, auth)
    if job.target_type == JobTargetType.LEGAL_ACT.value:
        return Permission.LEGAL_ACTS_EDIT in auth.permissions
    return False


def _can_cancel_permission(session: Session, job: BackgroundJob, auth: AuthContext) -> bool:
    if not _can_view_job(session, job, auth):
        return False
    if _is_job_admin(auth):
        return True
    if not _has_operation_permission(session, job, auth):
        return False
    return job.created_by_user_id is not None and job.created_by_user_id == auth.user.id


def _can_cancel_job(session: Session, job: BackgroundJob, auth: AuthContext) -> bool:
    if job.status not in ACTIVE_JOB_STATUSES or job.cancel_requested:
        return False
    return _can_cancel_permission(session, job, auth)


def _can_retry_job(session: Session, job: BackgroundJob, auth: AuthContext) -> bool:
    if job.status not in {JobStatus.FAILED.value, JobStatus.CANCELLED.value}:
        return False
    if not _has_operation_permission(session, job, auth):
        return False
    if job.target_type == JobTargetType.DOCUMENT.value:
        return session.get(Document, job.target_id) is not None
    if job.target_type == JobTargetType.LEGAL_ACT.value:
        return session.get(LegalAct, job.target_id) is not None
    return False


def job_response(session: Session, job: BackgroundJob, auth: AuthContext) -> JobResponse:
    if job.status == JobStatus.COMPLETED.value:
        progress_percent: int | None = 100
    elif job.progress_total > 0:
        progress_percent = min(
            100, max(0, round((job.progress_current / job.progress_total) * 100))
        )
    else:
        progress_percent = None

    return JobResponse(
        id=job.id,
        job_type=job.job_type,
        status=job.status,
        target_type=job.target_type,
        target_id=job.target_id,
        target_title=job.target_title,
        created_by_user_id=job.created_by_user_id,
        created_by_username=job.created_by.username if job.created_by is not None else None,
        payload=parse_job_json(job.payload_json),
        result=parse_job_json(job.result_json) if job.result_json else None,
        progress_current=job.progress_current,
        progress_total=job.progress_total,
        progress_percent=progress_percent,
        stage=job.stage,
        stage_message=job.stage_message,
        cancel_requested=job.cancel_requested,
        attempt=job.attempt,
        max_attempts=job.max_attempts,
        error_code=job.error_code,
        error_message=job.error_message,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        updated_at=job.updated_at,
        can_cancel=_can_cancel_job(session, job, auth),
        can_retry=_can_retry_job(session, job, auth),
    )


def _visibility_filter(auth: AuthContext):
    clauses = []
    if Permission.REPORTS_READ in auth.permissions:
        if Permission.DOCUMENTS_READ_ALL in auth.permissions:
            clauses.append(BackgroundJob.target_type == JobTargetType.DOCUMENT.value)
        else:
            own_doc_ids = select(Document.id).where(Document.user_id == auth.user.id)
            clauses.append(
                (BackgroundJob.target_type == JobTargetType.DOCUMENT.value)
                & or_(
                    BackgroundJob.target_id.in_(own_doc_ids),
                    BackgroundJob.target_owner_user_id == auth.user.id,
                    BackgroundJob.created_by_user_id == auth.user.id,
                )
            )
    if (
        Permission.LEGAL_ACTS_READ in auth.permissions
        or Permission.AUDIT_RUN in auth.permissions
    ):
        clauses.append(BackgroundJob.target_type == JobTargetType.LEGAL_ACT.value)
    if not clauses:
        return BackgroundJob.id == -1
    return or_(*clauses)


def create_jobs_router() -> APIRouter:
    router = APIRouter(prefix="/api/jobs", tags=["jobs"])

    @router.get("", response_model=list[JobResponse])
    def list_jobs(
        request: Request,
        response: Response,
        status: str | None = Query(default=None),
        active_only: bool = Query(default=False),
        job_type: str | None = Query(default=None),
        target_type: str | None = Query(default=None),
        target_id: int | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        auth: AuthContext = Depends(
            require_any_permission(
                Permission.REPORTS_READ,
                Permission.LEGAL_ACTS_READ,
                Permission.AUDIT_RUN,
            )
        ),
    ) -> list[JobResponse]:
        session_factory = request.app.state.session_factory
        with session_factory() as session:
            stmt = (
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(_visibility_filter(auth))
            )
            if active_only:
                stmt = stmt.where(BackgroundJob.status.in_(ACTIVE_JOB_STATUSES))
            elif status:
                stmt = stmt.where(BackgroundJob.status == status)
            if job_type:
                stmt = stmt.where(BackgroundJob.job_type == job_type)
            if target_type:
                stmt = stmt.where(BackgroundJob.target_type == target_type)
            if target_id is not None:
                stmt = stmt.where(BackgroundJob.target_id == target_id)

            total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
            response.headers["X-Total-Count"] = str(total)
            rows = session.scalars(
                stmt.order_by(BackgroundJob.created_at.desc(), BackgroundJob.id.desc())
                .offset(offset)
                .limit(limit)
            ).all()
            return [job_response(session, item, auth) for item in rows]

    @router.get("/{job_id}", response_model=JobResponse)
    def get_job(
        job_id: int,
        request: Request,
        auth: AuthContext = Depends(get_auth_context),
    ) -> JobResponse:
        session_factory = request.app.state.session_factory
        with session_factory() as session:
            job = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )
            if job is None or not _can_view_job(session, job, auth):
                raise ApiError(404, "job_not_found", "Background job does not exist")
            return job_response(session, job, auth)

    @router.get("/{job_id}/events")
    async def stream_job_events(
        job_id: int,
        request: Request,
        auth: AuthContext = Depends(get_auth_context),
    ) -> StreamingResponse:
        session_factory = request.app.state.session_factory
        with session_factory() as session:
            job = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )
            if job is None or not _can_view_job(session, job, auth):
                raise ApiError(404, "job_not_found", "Background job does not exist")
            initial = job_response(session, job, auth)

        async def _event_stream():
            last_signature = (
                initial.status,
                initial.progress_current,
                initial.progress_total,
                initial.stage,
                initial.stage_message,
                initial.cancel_requested,
                initial.updated_at.isoformat(),
            )
            yield f"event: job\ndata: {json.dumps(initial.model_dump(mode='json'), ensure_ascii=False)}\n\n"
            if initial.status in TERMINAL_JOB_STATUSES:
                return

            idle_ticks = 0
            while True:
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.5)
                idle_ticks += 1
                with session_factory() as session:
                    current = session.scalar(
                        select(BackgroundJob)
                        .options(selectinload(BackgroundJob.created_by))
                        .where(BackgroundJob.id == job_id)
                    )
                    if current is None or not _can_view_job(session, current, auth):
                        return
                    payload = job_response(session, current, auth)
                signature = (
                    payload.status,
                    payload.progress_current,
                    payload.progress_total,
                    payload.stage,
                    payload.stage_message,
                    payload.cancel_requested,
                    payload.updated_at.isoformat(),
                )
                if signature != last_signature:
                    last_signature = signature
                    idle_ticks = 0
                    yield (
                        f"event: job\ndata: "
                        f"{json.dumps(payload.model_dump(mode='json'), ensure_ascii=False)}\n\n"
                    )
                    if payload.status in TERMINAL_JOB_STATUSES:
                        return
                elif idle_ticks >= 30:
                    idle_ticks = 0
                    yield ": keep-alive\n\n"

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/{job_id}/cancel", response_model=JobResponse)
    def cancel_job(
        job_id: int,
        request: Request,
        auth: AuthContext = Depends(get_auth_context),
    ) -> JobResponse:
        session_factory = request.app.state.session_factory
        repo: JobRepository = request.app.state.job_repository
        with session_factory() as session:
            job = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )
            if job is None or not _can_view_job(session, job, auth):
                raise ApiError(404, "job_not_found", "Background job does not exist")
            if not _can_cancel_permission(session, job, auth):
                raise ApiError(
                    403,
                    "forbidden",
                    "You can only cancel your own jobs; administrators can cancel any job",
                )
            if job.status not in ACTIVE_JOB_STATUSES:
                raise ApiError(
                    409,
                    "job_not_cancellable",
                    f"Job in status '{job.status}' cannot be cancelled",
                )

        updated = repo.request_cancel(job_id)
        if updated is None:
            raise ApiError(404, "job_not_found", "Background job does not exist")
        if updated.status == JobStatus.CANCELLED.value:
            reset_target_after_terminal_interrupt(session_factory, updated)
        with session_factory() as session:
            reloaded = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )
            assert reloaded is not None
            return job_response(session, reloaded, auth)

    @router.post("/{job_id}/retry", response_model=JobResponse, status_code=202)
    def retry_job(
        job_id: int,
        request: Request,
        body: JobRetryRequest | None = None,
        auth: AuthContext = Depends(get_auth_context),
    ) -> JobResponse:
        session_factory = request.app.state.session_factory
        repo: JobRepository = request.app.state.job_repository
        with session_factory() as session:
            job = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job_id)
            )
            if job is None or not _can_view_job(session, job, auth):
                raise ApiError(404, "job_not_found", "Background job does not exist")
            if not _has_operation_permission(session, job, auth):
                raise ApiError(403, "forbidden", "Insufficient permissions to retry this job")
            if job.status not in {JobStatus.FAILED.value, JobStatus.CANCELLED.value}:
                raise ApiError(
                    409,
                    "job_not_retryable",
                    f"Job in status '{job.status}' cannot be retried",
                )

            payload: dict[str, Any] = parse_job_json(job.payload_json)
            target_title = job.target_title
            target_owner_user_id = job.target_owner_user_id
            if job.target_type == JobTargetType.LEGAL_ACT.value:
                act = session.get(LegalAct, job.target_id)
                if act is None:
                    raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
                target_title = act.title
                if body is not None and body.only_failed is not None:
                    payload["only_failed"] = body.only_failed
                    if body.only_failed:
                        payload.pop("chunk_id", None)
                elif act.processing_status == "partial" and "chunk_id" not in payload:
                    payload["only_failed"] = True
            elif job.target_type == JobTargetType.DOCUMENT.value:
                doc = session.get(Document, job.target_id)
                if doc is None:
                    raise ApiError(404, "document_not_found", "Document does not exist")
                target_title = doc.title
                target_owner_user_id = doc.user_id

            job_type = job.job_type
            target_type = job.target_type
            target_id = job.target_id

        new_job = repo.enqueue(
            job_type=job_type,
            target_type=target_type,
            target_id=target_id,
            target_title=target_title,
            target_owner_user_id=target_owner_user_id,
            created_by_user_id=auth.user.id,
            payload=payload,
        )
        with session_factory.begin() as session:
            if target_type == JobTargetType.LEGAL_ACT.value:
                act = session.get(LegalAct, target_id)
                if act is not None:
                    act.processing_status = "queued"
            elif target_type == JobTargetType.DOCUMENT.value and job_type == JobType.DOCUMENT_AUDIT.value:
                doc = session.get(Document, target_id)
                if doc is not None:
                    doc.status = DocumentStatus.PROCESSING.value

        if request.app.state.settings.job_execution_mode == "inline":
            request.app.state.job_worker.run_once()

        with session_factory() as session:
            reloaded = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == new_job.id)
            )
            assert reloaded is not None
            return job_response(session, reloaded, auth)

    return router
