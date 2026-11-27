"""FastAPI application factory and endpoint implementation."""

import json
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, File, Form, Query, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, inspect as inspect_schema, select, text as sa_text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session, selectinload

from edm_auditor.applicability import (
    ApplicabilityScope,
    InvalidSelection,
    RagCandidate,
    ResolutionResult,
    ResolutionStatus,
    SelectionConfig,
    SelectionMode,
)
from edm_auditor.applicability.rule_scope import (
    SOURCE_LEGAL_ACT,
    SOURCE_LLM,
    SOURCE_MANUAL,
    SOURCE_MIGRATION,
    RuleApplicability,
    apply_rule_applicability,
    generated_rule_applicability,
    split_generated_rule,
)
from edm_auditor.audit_engine.persistence import AuditPersistence, AuditSelectionRequired
from edm_auditor.audit_engine.matching import RuleMatcher, compare_structured
from edm_auditor.audit_engine import (
    AuditEngine,
    ChunkedStatementExtractor,
    LLMInterpreter,
)
from edm_auditor.audit_engine.neural_errors import AuditModelError, DocumentTooLargeForAudit
from edm_auditor.auth import (
    AuthError,
    DbLoginRateLimiter,
    Permission,
    ensure_initial_super_admin,
)
from edm_auditor.auth.dependencies import (
    AuthContext,
    get_auth_context,
    require_any_permission,
    require_permission,
)
from edm_auditor.database import (
    Base,
    DocumentRepository,
    create_engine_for,
    create_session_factory,
)
from edm_auditor.classification import (
    ClassificationModelError,
    ClassificationStatus,
    DocumentClassifier,
)
from edm_auditor.classification.store import (
    DocumentClassificationService,
    document_type_options,
    ensure_default_document_types_in_session,
    override_classification,
    record_type_suggestion,
    stored_classification,
)
from edm_auditor.database.enums import AuditSeverity, DocumentStatus, JobTargetType, JobType
from edm_auditor.database.models import (
    AuditFinding,
    AuditReport,
    AuditResolution,
    AuditRule,
    BackgroundJob,
    Document,
    DocumentStatement,
    DocumentType,
    DocumentTypeSuggestion,
    LegalAct,
    RuleExtractionResult,
    document_confirmed_types,
    legal_act_document_types,
    rule_document_types,
)
from edm_auditor.document_parser import parse_document
from edm_auditor.document_parser.exceptions import DocumentParserError
from edm_auditor.jobs import (
    DuplicateActiveJobError,
    JobRepository,
    JobWorker,
    ProviderRateLimiter,
)
from edm_auditor.jobs.handlers import (
    build_job_handlers,
    map_job_error,
    reset_target_after_terminal_interrupt,
)
from edm_auditor.jobs.legal_act_processor import (
    LegalActProcessor,
    modified_rule_fields as _modified_rule_fields,
    with_modified_fields as _with_modified_fields,
)
from edm_auditor.legal_structure import (
    STRUCTURE_VERSION,
    chunk_legal_act,
)
from edm_auditor.model_config import ModelSettings, detect_source_language
from edm_auditor.model_providers import (
    ModelRateLimited,
    ModelRequestTimeout,
    create_document_classification_provider,
    create_entity_extraction_provider,
    create_llm_provider,
    create_rule_extraction_provider,
)
from edm_auditor.model_providers import create_embedding_provider
from edm_auditor.report_export import (
    EXPORT_FORMATS,
    ExportedDocument,
    export_report,
)
from edm_auditor.rule_validation import (
    RuleValidationError,
    validate_generated_rule,
    validate_manual_constraint,
)
from edm_auditor.rag import (
    DatabaseIndexSourceLoader,
    PgVectorStore,
    RAGIndexer,
    RAGSearch,
    SQLiteVectorStore,
    normalize_source_text,
)

from .auth_routes import create_auth_router
from .config import ApiSettings
from .errors import ApiError, parser_error
from .jobs_routes import create_jobs_router, job_response
from .schemas import (
    AuditPreviewResponse,
    AuditRequestResponse,
    AuditSelectionRequest,
    ClassificationUpdate,
    DocumentDetailResponse,
    DocumentStatementResponse,
    DocumentTypeCreate,
    DocumentTypeResponse,
    DocumentTypeSuggestionAccept,
    DocumentTypeSuggestionResponse,
    DocumentTypeUpdate,
    JobResponse,
    LegalActEnqueueResponse,
    RagRecommendationResponse,
    RuleApplicabilityUpdate,
    RuleDecisionResponse,
    DocumentResponse,
    FindingResponse,
    LegalActResponse,
    LegalActCreate,
    LegalActDetailResponse,
    LegalActUpdate,
    LatestReportSummary,
    ReportResponse,
    ReportListResponse,
    ResolutionCreate,
    ResolutionResponse,
    RuleCreate,
    RuleResponse,
    RuleUpdate,
    StatementLinkRequest,
    LegalActDiagnosticsResponse,
    RuleExtractionDiagnosticResponse,
)
from .storage import store_upload

logger = logging.getLogger("edm_auditor.api")
trace_logger = logging.getLogger("edm_auditor.trace")

# A document without a stored result: it is classified again before an audit.
CLASSIFICATION_PENDING = "pending"
NEEDS_REPROCESSING = "needs_reprocessing"
RAG_RECOMMENDATION_THRESHOLD = 0.5
RAG_RECOMMENDATION_LIMIT = 5
RAG_QUERY_CHARS = 2000
RAG_INDEXED_RULE_FIELDS = ("subject", "constraint_text", "condition", "is_active")


def _setup_file_logging(log_file: Path) -> None:
    """Set up file logging so verbose HTTP and model dumps go only to the log file."""
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.DEBUG)

        app_logger = logging.getLogger("edm_auditor")
        resolved_path = str(log_file.resolve())
        if not any(
            isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == resolved_path
            for h in app_logger.handlers
        ):
            app_logger.addHandler(file_handler)

        trace_logger.setLevel(logging.DEBUG)
        trace_logger.propagate = False
        trace_logger.handlers.clear()
        trace_logger.addHandler(file_handler)
    except Exception as exc:
        logger.warning("Could not set up file logging at %s: %s", log_file, exc)


def create_app(
    *,
    settings: ApiSettings | None = None,
    session_factory=None,
) -> FastAPI:
    config = settings or ApiSettings.from_env()
    _setup_file_logging(config.log_file)
    engine = None
    if session_factory is None:
        engine = create_engine_for(
            config.database_url,
            pool_size=config.db_pool_size,
            max_overflow=config.db_max_overflow,
        )
        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
            engine.dispose()
        Base.metadata.create_all(engine)
        _require_current_schema(engine)
        session_factory = create_session_factory(engine)
    bound_engine = engine if engine is not None else getattr(session_factory, "kw", {}).get("bind")
    use_pgvector = bound_engine is not None and bound_engine.dialect.name == "postgresql"

    with session_factory.begin() as startup_session:
        if use_pgvector:
            # Serialize startup seeding across concurrent Uvicorn workers.
            startup_session.execute(sa_text("SELECT pg_advisory_xact_lock(728391045)"))
        ensure_default_document_types_in_session(startup_session)
        ensure_initial_super_admin(
            startup_session,
            username=config.initial_admin_username,
            email=config.initial_admin_email,
            password=config.initial_admin_password,
        )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        worker: JobWorker | None = getattr(application.state, "job_worker", None)
        if worker is not None and config.job_execution_mode == "embedded":
            worker.start()
        try:
            yield
        finally:
            if worker is not None and config.job_execution_mode == "embedded":
                worker.stop()
            if engine is not None:
                engine.dispose()

    app = FastAPI(
        title="EDM-Auditor API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if config.expose_docs else None,
        redoc_url="/redoc" if config.expose_docs else None,
        openapi_url="/openapi.json" if config.expose_docs else None,
    )
    app.state.settings = config
    app.state.session_factory = session_factory
    app.state.login_rate_limiter = DbLoginRateLimiter(session_factory)
    job_repository = JobRepository(session_factory)
    provider_rate_limiter = ProviderRateLimiter(session_factory)
    app.state.job_repository = job_repository
    app.state.provider_rate_limiter = provider_rate_limiter

    def rebuild_rag_index() -> None:
        model_settings = ModelSettings.from_toml(
            config.model_config,
            preset_name=None,
            source_language=config.source_language,
        )
        provider = create_embedding_provider(model_settings.embedding)
        sources = DatabaseIndexSourceLoader(session_factory).load()
        if use_pgvector:
            assert bound_engine is not None
            store = PgVectorStore(
                bound_engine,
                embedding_model=provider.model_name,
                dimension=provider.dimension,
                chunking_version=STRUCTURE_VERSION,
                check_metadata=False,
            )
            count = RAGIndexer(
                store,
                provider,
                max_chars=model_settings.processing.chunking.max_chars,
                overlap_chars=model_settings.processing.chunking.overlap_chars,
            ).build(sources)
        else:
            count = RAGIndexer(
                SQLiteVectorStore(
                    ":memory:",
                    embedding_model=provider.model_name,
                    dimension=provider.dimension,
                    chunking_version=STRUCTURE_VERSION,
                ),
                provider,
                max_chars=model_settings.processing.chunking.max_chars,
                overlap_chars=model_settings.processing.chunking.overlap_chars,
            ).build_atomic(
                sources,
                config.rag_index_path,
            )
        logger.info("Rebuilt RAG index: %s chunks", count)

    app.state.rebuild_rag_index = rebuild_rag_index
    model_settings = ModelSettings.from_toml(
        config.model_config,
        source_language=config.source_language,
    )
    llm_provider = create_llm_provider(model_settings.llm)
    neural_interpreter = LLMInterpreter(llm_provider)
    if model_settings.extractor is None:
        raise ValueError("configured model preset must declare an online extractor")
    provider = create_entity_extraction_provider(model_settings.extractor)
    document_processing = model_settings.document_processing
    statement_extractor = ChunkedStatementExtractor(
        provider,
        max_chars=document_processing.entity_chunk_max_chars,
        overlap_chars=document_processing.entity_chunk_overlap_chars,
        max_chunks=document_processing.entity_max_chunks,
        delay_seconds=model_settings.extractor.inter_chunk_delay_seconds,
        source_language=model_settings.processing.source_language,
        prompt_version=document_processing.statement_prompt_version,
    )
    rule_extractor = create_rule_extraction_provider(model_settings.extractor)
    classification = DocumentClassificationService(
        session_factory,
        DocumentClassifier(
            create_document_classification_provider(model_settings.extractor),
            min_confidence=document_processing.classification_min_confidence,
            head_chars=document_processing.classification_head_chars,
            tail_chars=document_processing.classification_tail_chars,
        ),
    )

    def rag_recommendations(text: str) -> list[RagCandidate]:
        """Find related legal context; the resolver only reports these results."""
        if use_pgvector:
            assert bound_engine is not None
            embedding = create_embedding_provider(model_settings.embedding)
            store = PgVectorStore(
                bound_engine,
                embedding_model=embedding.model_name,
                dimension=embedding.dimension,
                chunking_version=STRUCTURE_VERSION,
            )
            if store.count() == 0:
                return []
            results = RAGSearch(store, embedding).search(
                text[:RAG_QUERY_CHARS],
                k=RAG_RECOMMENDATION_LIMIT,
                active_rules_only=True,
            )
        else:
            if not config.rag_index_path.exists():
                return []
            embedding = create_embedding_provider(model_settings.embedding)
            store = SQLiteVectorStore(
                config.rag_index_path,
                embedding_model=embedding.model_name,
                dimension=embedding.dimension,
                chunking_version=STRUCTURE_VERSION,
            )
            results = RAGSearch(store, embedding).search(
                text[:RAG_QUERY_CHARS], k=RAG_RECOMMENDATION_LIMIT
            )
        return [
            RagCandidate(
                legal_act_id=result.chunk.legal_act_id,
                rule_id=result.chunk.rule_id,
                score=result.score,
                threshold=RAG_RECOMMENDATION_THRESHOLD,
            )
            for result in results
        ]

    def audit_persistence() -> AuditPersistence:
        embedding_provider = create_embedding_provider(model_settings.embedding)
        return AuditPersistence(
            session_factory,
            engine=AuditEngine(statement_extractor=statement_extractor),
            neural_interpreter=neural_interpreter,
            rag_recommender=rag_recommendations,
            statement_prompt_version=document_processing.statement_prompt_version,
            rule_matcher=RuleMatcher(
                llm_provider, embedding_provider, model_settings.matching
            ),
        )

    def ensure_classified(document_id: int) -> None:
        """Rules depend on the document type, so a missing result stops the request."""
        try:
            classification.ensure_classified(document_id)
        except ClassificationModelError as exc:
            raise _classification_error(exc) from exc

    legal_act_processor = LegalActProcessor(
        session_factory,
        rule_extractor,
        model_settings,
    )

    def process_legal_act(
        legal_act_id: int,
        *,
        only_failed: bool = False,
        target_chunk_id: str | None = None,
    ) -> None:
        """Extract, validate, and publish generated rules while preserving manual edits."""
        legal_act_processor.process(
            legal_act_id,
            only_failed=only_failed,
            target_chunk_id=target_chunk_id,
            chunker=chunk_legal_act,
        )

    job_handlers = build_job_handlers(
        session_factory=session_factory,
        legal_act_processor=legal_act_processor,
        rebuild_rag_index=rebuild_rag_index,
        audit_persistence_factory=audit_persistence,
        ensure_classified=ensure_classified,
        chunker_provider=lambda: chunk_legal_act,
    )
    job_worker = JobWorker(
        session_factory,
        job_handlers,
        rate_limiter=provider_rate_limiter,
        poll_interval_seconds=config.job_poll_interval_seconds,
        lease_timeout_seconds=config.job_lease_timeout_seconds,
        error_mapper=map_job_error,
        on_stale_terminal=lambda job: reset_target_after_terminal_interrupt(
            session_factory, job
        ),
    )
    app.state.job_worker = job_worker

    def _finish_enqueue(job: BackgroundJob, auth: AuthContext) -> JobResponse:
        if config.job_execution_mode == "inline":
            job_worker.run_once()
        with session_factory() as session:
            loaded = session.scalar(
                select(BackgroundJob)
                .options(selectinload(BackgroundJob.created_by))
                .where(BackgroundJob.id == job.id)
            )
            assert loaded is not None
            return job_response(session, loaded, auth)

    _REDACTED_HEADERS = frozenset({"cookie", "set-cookie", "authorization", "x-api-key"})
    _SENSITIVE_PATH_PREFIXES = ("/api/auth", "/api/users", "/api/groups")
    _STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def _sanitize_headers(raw_headers) -> dict[str, str]:
        return {
            key: ("[REDACTED]" if key.lower() in _REDACTED_HEADERS else value)
            for key, value in raw_headers.items()
        }

    def _is_origin_allowed(request) -> bool:
        origin = request.headers.get("origin")
        if not origin:
            return True
        normalized = origin.rstrip("/").lower()
        if normalized in {item.rstrip("/").lower() for item in config.trusted_origins}:
            return True
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        if not host:
            return False
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        return normalized == f"{scheme}://{host}".rstrip("/").lower()

    @app.middleware("http")
    async def request_logging_middleware(request, call_next):
        request_id = request.headers.get("X-Request-ID", uuid4().hex)
        request.state.request_id = request_id

        if request.method in _STATE_CHANGING_METHODS and not _is_origin_allowed(request):
            return _error_response(
                request,
                403,
                "csrf_origin_mismatch",
                "Request origin is not allowed",
            )

        headers_dict = _sanitize_headers(request.headers)
        content_type = request.headers.get("content-type", "")
        is_sensitive_path = any(
            request.url.path.startswith(prefix) for prefix in _SENSITIVE_PATH_PREFIXES
        )

        req_body_desc = ""
        if is_sensitive_path:
            req_body_desc = "[redacted sensitive payload]"
        elif not config.trace_log_bodies:
            req_body_desc = "[body logging disabled]"
        elif "application/json" in content_type:
            raw_body = await request.body()
            req_body_desc = raw_body.decode("utf-8", errors="replace")
        elif "multipart" in content_type:
            req_body_desc = f"[multipart form-data: {content_type}]"

        trace_logger.info(
            "--> %s %s [id=%s]\nHeaders: %s\nBody: %s",
            request.method,
            request.url.path + (f"?{request.url.query}" if request.url.query else ""),
            request_id,
            json.dumps(headers_dict, ensure_ascii=False),
            req_body_desc or "(empty)",
        )

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id

        resp_text = "[body logging disabled]"
        resp_content_type = response.headers.get("content-type", "")
        if is_sensitive_path:
            resp_text = "[redacted sensitive payload]"
        elif resp_content_type.startswith("text/event-stream"):
            resp_text = "[sse stream]"
        elif config.trace_log_bodies:
            chunks = [chunk async for chunk in response.body_iterator]

            async def _re_iterator():
                for c in chunks:
                    yield c

            response.body_iterator = _re_iterator()
            body_bytes = b"".join(chunks)
            resp_text = body_bytes.decode("utf-8", errors="replace")
            if len(resp_text) > 4000:
                resp_text = resp_text[:4000] + "... [truncated]"

        trace_logger.info(
            "<-- %d %s %s [id=%s]\nHeaders: %s\nBody: %s",
            response.status_code,
            request.method,
            request.url.path,
            request_id,
            json.dumps(_sanitize_headers(response.headers), ensure_ascii=False),
            resp_text or "(empty)",
        )
        return response

    @app.exception_handler(AuthError)
    async def handle_auth_error(request, exc: AuthError):
        return _error_response(request, exc.status_code, exc.code, exc.message)

    @app.exception_handler(DuplicateActiveJobError)
    async def handle_duplicate_job_error(request, exc: DuplicateActiveJobError):
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": "job_already_running",
                    "message": str(exc),
                    "job_id": exc.existing_job_id,
                }
            },
            headers={"X-Request-ID": getattr(request.state, "request_id", "")},
        )

    app.include_router(create_auth_router())
    app.include_router(create_jobs_router())

    @app.exception_handler(ApiError)
    async def handle_api_error(request, exc):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
            headers={"X-Request-ID": request.state.request_id},
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request, exc):
        return _error_response(
            request, 422, "validation_error", _validation_message(exc.errors())
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request, exc):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error_response(request, exc.status_code, code, str(exc.detail))

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request, exc):
        logger.exception("Unhandled error", exc_info=exc)
        return _error_response(request, 500, "internal_error", "Internal server error")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def _assert_document_access(document_id: int, auth: AuthContext) -> None:
        with session_factory() as session:
            _require_document_access(session.get(Document, document_id), auth)

    @app.get("/api/document-types", response_model=list[DocumentTypeResponse])
    def list_document_types(
        include_inactive: bool = False,
        _: AuthContext = Depends(get_auth_context),
    ) -> list[DocumentTypeResponse]:
        with session_factory() as session:
            statement = select(DocumentType).order_by(DocumentType.code)
            if not include_inactive:
                statement = statement.where(DocumentType.is_active.is_(True))
            return [
                DocumentTypeResponse.model_validate(item)
                for item in session.scalars(statement).all()
            ]

    @app.post("/api/document-types", response_model=DocumentTypeResponse, status_code=201)
    def create_document_type(
        payload: DocumentTypeCreate,
        _: AuthContext = Depends(require_permission(Permission.DOCUMENT_TYPES_EDIT)),
    ) -> DocumentTypeResponse:
        with session_factory.begin() as session:
            document_type = _save_document_type(
                session, payload.code, payload.name, payload.description
            )
            session.flush()
            return DocumentTypeResponse.model_validate(document_type)

    @app.patch("/api/document-types/{code}", response_model=DocumentTypeResponse)
    def update_document_type(
        code: str,
        payload: DocumentTypeUpdate,
        _: AuthContext = Depends(require_permission(Permission.DOCUMENT_TYPES_EDIT)),
    ) -> DocumentTypeResponse:
        """Models read the name and the description when they choose a type."""
        with session_factory.begin() as session:
            document_type = session.get(DocumentType, code)
            if document_type is None:
                raise ApiError(404, "document_type_not_found", "Document type does not exist")
            for field, value in payload.model_dump(exclude_unset=True).items():
                setattr(document_type, field, value)
            session.flush()
            return DocumentTypeResponse.model_validate(document_type)

    @app.get(
        "/api/document-type-suggestions",
        response_model=list[DocumentTypeSuggestionResponse],
    )
    def list_document_type_suggestions(
        status: str = "pending",
        _: AuthContext = Depends(require_permission(Permission.DOCUMENT_TYPES_READ)),
    ) -> list[DocumentTypeSuggestionResponse]:
        with session_factory() as session:
            return [
                DocumentTypeSuggestionResponse.model_validate(item)
                for item in session.scalars(
                    select(DocumentTypeSuggestion)
                    .where(DocumentTypeSuggestion.status == status)
                    .order_by(DocumentTypeSuggestion.id)
                ).all()
            ]

    @app.post(
        "/api/document-type-suggestions/{suggestion_id}/accept",
        response_model=DocumentTypeResponse,
        status_code=201,
    )
    def accept_document_type_suggestion(
        suggestion_id: int,
        payload: DocumentTypeSuggestionAccept,
        _: AuthContext = Depends(require_permission(Permission.DOCUMENT_TYPES_EDIT)),
    ) -> DocumentTypeResponse:
        """Add the suggested type; existing documents and rules are classified again on request."""
        with session_factory.begin() as session:
            suggestion = _pending_suggestion(session, suggestion_id)
            document_type = _save_document_type(
                session,
                payload.code,
                payload.name or suggestion.name,
                payload.description or suggestion.reason or suggestion.name,
            )
            suggestion.status = "accepted"
            suggestion.accepted_code = payload.code
            session.flush()
            return DocumentTypeResponse.model_validate(document_type)

    @app.post(
        "/api/document-type-suggestions/{suggestion_id}/dismiss", status_code=204
    )
    def dismiss_document_type_suggestion(
        suggestion_id: int,
        _: AuthContext = Depends(require_permission(Permission.DOCUMENT_TYPES_EDIT)),
    ) -> None:
        with session_factory.begin() as session:
            _pending_suggestion(session, suggestion_id).status = "dismissed"

    @app.delete("/api/document-types/{code}", status_code=204)
    def delete_document_type(
        code: str,
        _: AuthContext = Depends(require_permission(Permission.DOCUMENT_TYPES_EDIT)),
    ) -> None:
        """Deactivate a type: historical links keep referring to a stable code."""
        with session_factory.begin() as session:
            document_type = session.get(DocumentType, code)
            if document_type is None:
                raise ApiError(404, "document_type_not_found", "Document type does not exist")
            dependencies = _document_type_dependencies(session, code)
            if dependencies:
                raise ApiError(
                    409,
                    "document_type_in_use",
                    f"Document type is used by: {', '.join(dependencies)}",
                )
            document_type.is_active = False

    @app.get("/api/documents", response_model=list[DocumentResponse])
    def list_documents(
        response: Response,
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        status: str | None = Query(default=None),
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> list[DocumentResponse]:
        with session_factory() as session:
            statement = select(Document).options(selectinload(Document.owner))
            if Permission.DOCUMENTS_READ_ALL not in auth.permissions:
                statement = statement.where(Document.user_id == auth.user.id)
            if status:
                statement = statement.where(Document.status == status)
            _set_total_count(session, response, statement)
            statement = statement.order_by(Document.id.desc()).offset(offset).limit(limit)
            return [_document_response(item) for item in session.scalars(statement).all()]

    @app.post("/api/documents/upload", response_model=DocumentResponse, status_code=201)
    async def upload_document(
        file: UploadFile = File(...),
        title: str | None = Form(default=None),
        auth: AuthContext = Depends(require_permission(Permission.DOCUMENTS_UPLOAD)),
    ) -> DocumentResponse:
        try:
            path, _ = await store_upload(
                file, config.upload_dir, config.max_upload_bytes
            )
        except ValueError as exc:
            raise ApiError(413, "document_too_large", str(exc)) from exc
        try:
            parsed = parse_document(path, max_size_bytes=config.max_upload_bytes)
            if not parsed.text.strip():
                path.unlink(missing_ok=True)
                raise _empty_document_error()
            repository = DocumentRepository(session_factory)
            document = repository.save_parsed_document(
                parsed,
                title=title or Path(file.filename or path.name).stem,
                file_path=path,
                user_id=auth.user.id,
            )
            document_id = document.id
        except DocumentParserError as exc:
            path.unlink(missing_ok=True)
            raise parser_error(exc) from exc
        try:
            await run_in_threadpool(classification.classify, document_id)
        except ClassificationModelError:
            # The upload itself succeeded; the type is requested again before an audit.
            logger.warning("Document %s was saved without a type", document_id)
        with session_factory() as session:
            loaded = session.scalar(
                select(Document)
                .options(selectinload(Document.owner))
                .where(Document.id == document_id)
            )
            return _document_response(loaded)

    @app.get("/api/documents/{document_id}", response_model=DocumentDetailResponse)
    def get_document(
        document_id: int,
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> DocumentDetailResponse:
        with session_factory() as session:
            document = _require_document_access(
                session.scalar(
                    select(Document)
                    .options(
                        selectinload(Document.statements),
                        selectinload(Document.owner),
                    )
                    .where(Document.id == document_id)
                ),
                auth,
            )
            return DocumentDetailResponse(
                **_document_response(document).model_dump(),
                text=document.raw_text,
                statements_version=document.statements_version,
                statements=[_statement_response(item) for item in document.statements],
            )

    @app.get(
        "/api/documents/{document_id}/statements",
        response_model=list[DocumentStatementResponse],
    )
    def list_document_statements(
        document_id: int,
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> list[DocumentStatementResponse]:
        with session_factory() as session:
            document = _require_document_access(
                session.scalar(
                    select(Document)
                    .options(selectinload(Document.statements))
                    .where(Document.id == document_id)
                ),
                auth,
            )
            return [_statement_response(item) for item in document.statements]

    @app.post(
        "/api/documents/{document_id}/statements/extract",
        response_model=list[DocumentStatementResponse],
        responses={202: {"model": JobResponse}},
    )
    def extract_document_statements(
        document_id: int,
        force: bool = Query(default=False),
        background: bool = Query(default=False),
        auth: AuthContext = Depends(require_permission(Permission.AUDIT_RUN)),
    ):
        _assert_document_access(document_id, auth)
        if background:
            with session_factory() as session:
                doc = _require_document_access(session.get(Document, document_id), auth)
                title = doc.title
                owner_id = doc.user_id
            job = job_repository.enqueue(
                job_type=JobType.DOCUMENT_STATEMENTS_EXTRACT,
                target_type=JobTargetType.DOCUMENT,
                target_id=document_id,
                target_title=title,
                target_owner_user_id=owner_id,
                created_by_user_id=auth.user.id,
                payload={"force": force},
            )
            return JSONResponse(
                status_code=202,
                content=_finish_enqueue(job, auth).model_dump(mode="json"),
            )
        try:
            audit_persistence().extract_document_statements(document_id, force=force)
        except LookupError as exc:
            raise ApiError(404, "document_not_found", str(exc)) from exc
        except DocumentTooLargeForAudit as exc:
            raise ApiError(413, "document_too_large_for_audit", str(exc)) from exc
        except AuditModelError as exc:
            raise _model_failure(
                exc,
                ApiError(503, "model_provider_error", f"Statement extraction failed: {exc}"),
            ) from exc
        with session_factory() as session:
            document = session.scalar(
                select(Document)
                .options(selectinload(Document.statements))
                .where(Document.id == document_id)
            )
            return [_statement_response(item) for item in document.statements]

    @app.patch(
        "/api/documents/{document_id}/statements/{statement_id}/link",
        response_model=ReportResponse,
    )
    def link_document_statement(
        document_id: int,
        statement_id: int,
        payload: StatementLinkRequest,
        auth: AuthContext = Depends(require_permission(Permission.AUDIT_RUN)),
    ) -> ReportResponse:
        """Manually bind or unbind a document statement to an audit rule in the target report."""
        with session_factory.begin() as session:
            document = _require_document_access(session.get(Document, document_id), auth)
            statement = session.get(DocumentStatement, statement_id)
            if statement is None or statement.document_id != document_id:
                raise ApiError(404, "not_found", "Statement does not exist")

            report_stmt = (
                select(AuditReport)
                .options(
                    selectinload(AuditReport.findings),
                    selectinload(AuditReport.resolutions),
                )
                .where(AuditReport.document_id == document_id)
            )
            if payload.report_id is not None:
                report_stmt = report_stmt.where(AuditReport.id == payload.report_id)
            else:
                report_stmt = report_stmt.order_by(
                    AuditReport.created_at.desc(), AuditReport.id.desc()
                )
            report = session.scalar(report_stmt.limit(1))
            if report is None:
                raise ApiError(404, "report_not_found", "Report does not exist")

            rule: AuditRule | None = None
            act: LegalAct | None = None
            if payload.rule_id is not None:
                rule = session.get(AuditRule, payload.rule_id)
                if rule is None:
                    raise ApiError(404, "rule_not_found", "Rule does not exist")
                if rule.legal_act_id is not None:
                    act = session.get(LegalAct, rule.legal_act_id)

            summary = _parse_summary(report.summary)
            matching = summary.get("matching")
            if not isinstance(matching, dict):
                matching = {}
                summary["matching"] = matching
            pairs = [
                item
                for item in matching.get("pairs", [])
                if isinstance(item, dict)
                and item.get("statement_id") != statement_id
                and (rule is None or item.get("rule_id") != rule.id)
            ]

            # Remove findings previously tied to this statement or to the target rule.
            remaining_findings: list[AuditFinding] = []
            for finding in report.findings:
                same_span = (
                    finding.start_char == statement.start_char
                    and finding.end_char == statement.end_char
                )
                same_rule = rule is not None and finding.rule_id == rule.id
                if same_span or same_rule:
                    session.delete(finding)
                else:
                    remaining_findings.append(finding)

            if rule is not None:
                rule_constraint = json.loads(rule.constraint_json) if rule.constraint_json else None
                stmt_constraint = (
                    json.loads(statement.constraint_json) if statement.constraint_json else None
                )
                comp = compare_structured(rule_constraint, stmt_constraint)
                mode = "structured" if comp is not None else "model"
                is_violation = (not comp) if comp is not None else True
                pairs.append(
                    {
                        "rule_id": rule.id,
                        "rule_code": rule.rule_code,
                        "statement_id": statement.id,
                        "mode": mode,
                        "is_violation": is_violation,
                        "manual": True,
                    }
                )
                if is_violation:
                    finding_key = f"{rule.rule_code}:{statement.start_char}:{statement.end_char}"
                    new_finding = AuditFinding(
                        report_id=report.id,
                        rule_id=rule.id,
                        legal_act_id=rule.legal_act_id,
                        severity=rule.severity,
                        description=rule.constraint_text or rule.subject,
                        start_char=statement.start_char,
                        end_char=statement.end_char,
                        quote=document.raw_text[statement.start_char : statement.end_char]
                        or statement.source_quote,
                        recommendation=None,
                        finding_key=finding_key,
                        rule_code=rule.rule_code,
                        rule_name=rule.subject,
                        legal_act_code=act.code if act is not None else None,
                        legal_act_title=act.title if act is not None else None,
                        norm_quote=rule.source_quote,
                        statement_text=statement.statement_text,
                        evaluation_mode=mode,
                    )
                    session.add(new_finding)
                    remaining_findings.append(new_finding)

            matching["pairs"] = pairs
            report.summary = json.dumps(summary, ensure_ascii=False, sort_keys=True)
            report.total_findings = len(remaining_findings)
            report.critical_count = sum(1 for item in remaining_findings if item.severity == "critical")
            report.high_count = sum(1 for item in remaining_findings if item.severity == "high")
            report.medium_count = sum(1 for item in remaining_findings if item.severity == "medium")
            report.low_count = sum(1 for item in remaining_findings if item.severity == "low")
            session.flush()
            session.refresh(report)
            return _report_response(report)

    @app.delete("/api/documents/{document_id}", status_code=204)
    def delete_document(
        document_id: int,
        auth: AuthContext = Depends(
            require_any_permission(
                Permission.DOCUMENTS_DELETE_OWN, Permission.DOCUMENTS_DELETE_ANY
            )
        ),
    ) -> None:
        """Delete the document with its reports; the file goes once the data is gone."""
        with session_factory.begin() as session:
            document = _require_document_access(session.get(Document, document_id), auth)
            if (
                Permission.DOCUMENTS_DELETE_ANY not in auth.permissions
                and document.user_id != auth.user.id
            ):
                raise ApiError(403, "forbidden", "You can only delete your own documents")
            file_path = Path(document.file_path)
            session.delete(document)
        _remove_upload(file_path, config.upload_dir)

    @app.post(
        "/api/documents/{document_id}/classify",
        response_model=DocumentResponse,
    )
    def classify_document_endpoint(
        document_id: int,
        auth: AuthContext = Depends(require_permission(Permission.AUDIT_RUN)),
    ) -> DocumentResponse:
        _assert_document_access(document_id, auth)
        try:
            classification.classify(document_id)
        except LookupError as exc:
            raise ApiError(404, "document_not_found", "Document does not exist") from exc
        except ClassificationModelError as exc:
            raise _classification_error(exc) from exc
        with session_factory() as session:
            loaded = session.scalar(
                select(Document)
                .options(selectinload(Document.owner))
                .where(Document.id == document_id)
            )
            return _document_response(loaded)

    @app.patch(
        "/api/documents/{document_id}/classification",
        response_model=DocumentResponse,
    )
    def update_classification(
        document_id: int,
        payload: ClassificationUpdate,
        auth: AuthContext = Depends(require_permission(Permission.AUDIT_RUN)),
    ) -> DocumentResponse:
        with session_factory.begin() as session:
            document = _require_document_access(
                session.scalar(
                    select(Document)
                    .options(selectinload(Document.owner))
                    .where(Document.id == document_id)
                ),
                auth,
            )
            types = _active_document_types(session, payload.confirmed_document_types)
            override_classification(session, document, [item.code for item in types])
            session.flush()
            return _document_response(document)

    @app.post(
        "/api/documents/{document_id}/audit/preview",
        response_model=AuditPreviewResponse,
    )
    def preview_audit(
        document_id: int,
        selection: AuditSelectionRequest | None = None,
        auth: AuthContext = Depends(require_permission(Permission.AUDIT_RUN)),
    ) -> AuditPreviewResponse:
        _assert_document_access(document_id, auth)
        ensure_classified(document_id)
        requested = _selection_config(session_factory, selection)
        try:
            resolution = audit_persistence().preview(document_id, requested)
        except LookupError as exc:
            raise ApiError(404, "document_not_found", str(exc)) from exc
        with session_factory() as session:
            classification = stored_classification(session.get(Document, document_id))
        return AuditPreviewResponse(
            document_id=document_id,
            status=resolution.status.value,
            selection_mode=requested.mode.value,
            classification_status=classification.status.value,
            classification_confidence=classification.confidence,
            confirmed_document_types=list(classification.confirmed_document_types),
            candidate_document_types=[
                item.as_dict() for item in classification.candidate_types
            ],
            selected_rule_ids=list(resolution.selected_rule_ids),
            decisions=[
                RuleDecisionResponse(
                    rule_id=item.rule_id,
                    rule_code=item.rule_code,
                    subject=item.subject,
                    legal_act_id=item.legal_act_id,
                    applicability_scope=item.applicability_scope,
                    document_types=list(item.document_types),
                    selected=item.selected,
                    reason=item.reason.value,
                )
                for item in resolution.decisions
            ],
            warnings=[item.value for item in resolution.warnings],
            rag_recommendations=[
                RagRecommendationResponse(
                    legal_act_id=item.legal_act_id,
                    rule_id=item.rule_id,
                    score=item.score,
                    threshold=item.threshold,
                    reason=item.reason,
                )
                for item in resolution.recommendations
            ],
        )

    @app.post(
        "/api/documents/{document_id}/audit",
        response_model=AuditRequestResponse,
        responses={202: {"model": JobResponse}},
    )
    def audit_document(
        document_id: int,
        selection: AuditSelectionRequest | None = None,
        background: bool = Query(default=False),
        auth: AuthContext = Depends(require_permission(Permission.AUDIT_RUN)),
    ):
        _assert_document_access(document_id, auth)
        ensure_classified(document_id)
        selection_cfg = _selection_config(session_factory, selection)
        if background:
            persistence = audit_persistence()
            try:
                resolution = persistence.preview(document_id, selection_cfg)
            except LookupError as exc:
                raise ApiError(404, "document_not_found", str(exc)) from exc
            if resolution.status is not ResolutionStatus.READY:
                raise _selection_error(resolution)
            with session_factory() as session:
                doc = _require_document_access(session.get(Document, document_id), auth)
                if (
                    doc.statements_version != document_processing.statement_prompt_version
                    and statement_extractor.chunk_count(doc.raw_text)
                    > document_processing.entity_max_chunks
                ):
                    raise ApiError(
                        413,
                        "document_too_large_for_audit",
                        f"Document exceeds maximum statement chunks ({document_processing.entity_max_chunks})",
                    )
                title = doc.title
                owner_id = doc.user_id
            payload: dict[str, object] = {}
            if selection is not None:
                payload["selection"] = selection.model_dump(mode="json")
            job = job_repository.enqueue(
                job_type=JobType.DOCUMENT_AUDIT,
                target_type=JobTargetType.DOCUMENT,
                target_id=document_id,
                target_title=title,
                target_owner_user_id=owner_id,
                created_by_user_id=auth.user.id,
                payload=payload,
            )
            with session_factory.begin() as session:
                doc_row = session.get(Document, document_id)
                if doc_row is not None:
                    doc_row.status = DocumentStatus.PROCESSING.value
            return JSONResponse(
                status_code=202,
                content=_finish_enqueue(job, auth).model_dump(mode="json"),
            )
        try:
            report = audit_persistence().audit_document(
                document_id, selection_cfg
            )
        except LookupError as exc:
            raise ApiError(404, "document_not_found", str(exc)) from exc
        except AuditSelectionRequired as exc:
            raise _selection_error(exc.resolution) from exc
        except DocumentTooLargeForAudit as exc:
            raise ApiError(413, "document_too_large_for_audit", str(exc)) from exc
        except AuditModelError as exc:
            logger.exception("Audit of document %s failed", document_id)
            raise _model_failure(
                exc,
                ApiError(503, "model_provider_error", f"Audit was not completed: {exc}"),
            ) from exc
        except (ValueError, TypeError) as exc:
            raise ApiError(422, "audit_configuration_error", str(exc)) from exc
        return AuditRequestResponse(
            report_id=report.id,
            document_id=report.document_id,
            total_findings=report.total_findings,
            status="audited",
        )

    @app.get(
        "/api/documents/{document_id}/report",
        response_model=ReportResponse,
    )
    def get_report(
        document_id: int,
        report_id: int | None = Query(default=None),
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> ReportResponse:
        with session_factory() as session:
            doc = session.get(Document, document_id)
            if doc is not None and not _can_access_document(doc, auth):
                raise ApiError(404, "report_not_found", "Audit report does not exist")
            statement = (
                select(AuditReport)
                .options(
                    selectinload(AuditReport.findings),
                    selectinload(AuditReport.resolutions),
                )
                .where(AuditReport.document_id == document_id)
            )
            if report_id is not None:
                statement = statement.where(AuditReport.id == report_id)
            else:
                statement = statement.order_by(
                    AuditReport.created_at.desc(), AuditReport.id.desc()
                )
            report = session.scalar(statement)
            if report is None:
                raise ApiError(404, "report_not_found", "Audit report does not exist")
            return _report_response(report)

    @app.get("/api/reports/{report_id}", response_model=ReportResponse)
    def get_report_by_id(
        report_id: int,
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> ReportResponse:
        with session_factory() as session:
            report = _require_report_access(
                session.scalar(
                    select(AuditReport)
                    .options(
                        selectinload(AuditReport.document),
                        selectinload(AuditReport.findings),
                        selectinload(AuditReport.resolutions),
                    )
                    .where(AuditReport.id == report_id)
                ),
                auth,
            )
            return _report_response(report)

    @app.get(
        "/api/reports/{report_id}/resolutions",
        response_model=list[ResolutionResponse],
    )
    def list_report_resolutions(
        report_id: int,
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> list[ResolutionResponse]:
        with session_factory() as session:
            report = _require_report_access(
                session.scalar(
                    select(AuditReport)
                    .options(
                        selectinload(AuditReport.document),
                        selectinload(AuditReport.resolutions),
                    )
                    .where(AuditReport.id == report_id)
                ),
                auth,
            )
            return [_resolution_response(item) for item in report.resolutions]

    @app.post(
        "/api/reports/{report_id}/resolutions",
        response_model=ResolutionResponse,
        status_code=201,
    )
    def create_report_resolution(
        report_id: int,
        payload: ResolutionCreate,
        auth: AuthContext = Depends(require_permission(Permission.RESOLUTIONS_WRITE)),
    ) -> ResolutionResponse:
        with session_factory.begin() as session:
            report = _require_report_access(
                session.scalar(
                    select(AuditReport)
                    .options(selectinload(AuditReport.document))
                    .where(AuditReport.id == report_id)
                ),
                auth,
            )
            resolution = AuditResolution(
                report_id=report.id,
                author_id=auth.user.id,
                author_name=auth.user.full_name or auth.user.username,
                decision=payload.decision,
                comment=payload.comment.strip(),
            )
            session.add(resolution)
            session.flush()
            return _resolution_response(resolution)

    @app.get(
        "/api/reports/{report_id}/export",
        response_class=Response,
        responses={200: {"content": {"text/html": {}}, "description": "The report file"}},
    )
    def export_report_file(
        report_id: int,
        export_format: str = Query(default="html", alias="format"),
        timezone: str = Query(default="UTC", max_length=100),
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_EXPORT)),
    ) -> Response:
        """Download the report as a file; dates are shown in the given IANA time zone."""
        if export_format not in EXPORT_FORMATS:
            raise ApiError(
                422,
                "unsupported_export_format",
                f"Supported formats: {', '.join(EXPORT_FORMATS)}",
            )
        try:
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ApiError(422, "invalid_timezone", f"Unknown time zone: {timezone}") from exc
        with session_factory() as session:
            report = _require_report_access(
                session.scalar(
                    select(AuditReport)
                    .options(
                        selectinload(AuditReport.document),
                        selectinload(AuditReport.findings),
                        selectinload(AuditReport.resolutions),
                    )
                    .where(AuditReport.id == report_id)
                ),
                auth,
            )
            document = ExportedDocument(
                title=report.document.title,
                file_type=report.document.file_type,
                text=report.document.raw_text,
            )
            exported = export_report(_report_response(report), document, export_format, zone)
        return Response(
            content=exported.content,
            media_type=exported.media_type,
            headers={"Content-Disposition": exported.content_disposition},
        )

    @app.get("/api/reports", response_model=list[ReportListResponse])
    def list_reports(
        response: Response,
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        document_id: int | None = Query(default=None),
        auth: AuthContext = Depends(require_permission(Permission.REPORTS_READ)),
    ) -> list[ReportListResponse]:
        with session_factory() as session:
            statement = select(AuditReport, Document.title).join(
                Document, Document.id == AuditReport.document_id
            )
            if Permission.DOCUMENTS_READ_ALL not in auth.permissions:
                statement = statement.where(Document.user_id == auth.user.id)
            if document_id is not None:
                statement = statement.where(AuditReport.document_id == document_id)
            _set_total_count(session, response, statement)
            statement = (
                statement.order_by(AuditReport.created_at.desc(), AuditReport.id.desc())
                .offset(offset)
                .limit(limit)
            )
            result = []
            for report, document_title in session.execute(statement):
                summary = _parse_summary(report.summary)
                neural = summary.get("neural", {})
                result.append(
                    ReportListResponse(
                        id=report.id,
                        document_id=report.document_id,
                        document_title=document_title,
                        total_findings=report.total_findings,
                        critical_count=report.critical_count,
                        high_count=report.high_count,
                        medium_count=report.medium_count,
                        low_count=report.low_count,
                        created_at=report.created_at,
                        neural_status=neural.get("status", "not_requested"),
                        selection_mode=summary.get("selection", {}).get("selection_mode"),
                    )
                )
            return result

    @app.get("/api/rules", response_model=list[RuleResponse])
    def list_rules(
        response: Response,
        is_active: bool | None = None,
        document_type: str | None = None,
        applicability_scope: ApplicabilityScope | None = None,
        legal_act_id: int | None = None,
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        _: AuthContext = Depends(
            require_any_permission(Permission.RULES_READ, Permission.AUDIT_RUN)
        ),
    ) -> list[RuleResponse]:
        with session_factory() as session:
            statement = select(AuditRule)
            if is_active is not None:
                statement = statement.where(AuditRule.is_active.is_(is_active))
            if document_type is not None:
                statement = statement.join(rule_document_types).where(
                    rule_document_types.c.document_type_code == document_type
                )
            if applicability_scope is not None:
                statement = statement.where(
                    AuditRule.applicability_scope == applicability_scope.value
                )
            if legal_act_id is not None:
                statement = statement.where(AuditRule.legal_act_id == legal_act_id)
            _set_total_count(session, response, statement)
            statement = statement.order_by(AuditRule.id).offset(offset).limit(limit)
            return [
                _rule_response(rule)
                for rule in session.scalars(statement).all()
            ]

    @app.get("/api/rules/{rule_id}", response_model=RuleResponse)
    def get_rule(
        rule_id: int,
        _: AuthContext = Depends(
            require_any_permission(Permission.RULES_READ, Permission.AUDIT_RUN)
        ),
    ) -> RuleResponse:
        with session_factory() as session:
            rule = session.get(AuditRule, rule_id)
            if rule is None:
                raise ApiError(404, "rule_not_found", "Audit rule does not exist")
            return _rule_response(rule)

    @app.post("/api/rules", response_model=RuleResponse, status_code=201)
    def create_rule(
        payload: RuleCreate,
        _: AuthContext = Depends(require_permission(Permission.RULES_EDIT)),
    ) -> RuleResponse:
        _require_valid_severity(payload.severity)
        try:
            normalized_constraint = validate_manual_constraint(payload.constraint_json)
        except RuleValidationError as exc:
            raise ApiError(422, exc.code, exc.message) from exc
        with session_factory.begin() as session:
            if payload.legal_act_id is not None and session.get(
                LegalAct, payload.legal_act_id
            ) is None:
                raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
            rule = AuditRule(
                rule_code=payload.rule_code,
                subject=payload.subject,
                constraint_text=payload.constraint_text,
                constraint_json=(
                    json.dumps(normalized_constraint, ensure_ascii=False, sort_keys=True)
                    if normalized_constraint is not None else None
                ),
                condition=payload.condition,
                severity=payload.severity,
                legal_act_id=payload.legal_act_id,
            )
            apply_rule_applicability(
                rule,
                _manual_applicability(
                    session, payload.applicability_scope, payload.document_types
                ),
            )
            session.add(rule)
            try:
                session.flush()
            except IntegrityError as exc:
                if "UNIQUE constraint failed" in str(exc.orig):
                    raise ApiError(409, "rule_conflict", "Rule code already exists") from exc
                logger.exception("Could not persist rule %s", payload.rule_code)
                raise ApiError(
                    500,
                    "rule_persistence_error",
                    "Rule could not be saved; check the database schema",
                ) from exc
            response = _rule_response(rule)
        try:
            rebuild_rag_index()
        except Exception as exc:
            logger.exception("Could not rebuild RAG index after rule creation")
            raise ApiError(
                503, "rag_index_error", "Rule saved, but RAG index rebuild failed"
            ) from exc
        return response

    @app.patch("/api/rules/{rule_id}", response_model=RuleResponse)
    def update_rule(
        rule_id: int,
        payload: RuleUpdate,
        _: AuthContext = Depends(require_permission(Permission.RULES_EDIT)),
    ) -> RuleResponse:
        changes = payload.model_dump(exclude_unset=True)
        if "severity" in changes:
            _require_valid_severity(changes["severity"])
        if "constraint_json" in changes:
            try:
                changes["constraint_json"] = validate_manual_constraint(changes["constraint_json"])
            except RuleValidationError as exc:
                raise ApiError(422, exc.code, exc.message) from exc
        with session_factory.begin() as session:
            rule = session.get(AuditRule, rule_id)
            if rule is None:
                raise ApiError(404, "rule_not_found", "Audit rule does not exist")
            if changes.get("is_active") and not rule.is_active:
                _require_active_rule_types(rule)
            if "constraint_json" in changes:
                changes["constraint_json"] = (
                    json.dumps(changes["constraint_json"], ensure_ascii=False, sort_keys=True)
                    if changes["constraint_json"] is not None else None
                )
            indexed_change = any(
                field in changes and changes[field] != getattr(rule, field)
                for field in RAG_INDEXED_RULE_FIELDS
            )
            if rule.is_generated:
                modified = _modified_rule_fields(rule)
                for field, value in changes.items():
                    if value != getattr(rule, field):
                        modified.add(field)
                if modified:
                    rule.applicability_auto = _with_modified_fields(
                        rule.applicability_auto, modified
                    )
            for field, value in changes.items():
                setattr(rule, field, value)
            session.flush()
            response = _rule_response(rule)
            rebuild_index = indexed_change and rule.legal_act_id is not None
        if rebuild_index:
            try:
                rebuild_rag_index()
            except Exception as exc:
                logger.exception("Could not rebuild RAG index after rule update")
                raise ApiError(
                    503, "rag_index_error", "Rule saved, but RAG index rebuild failed"
                ) from exc
        return response

    @app.patch("/api/rules/{rule_id}/applicability", response_model=RuleResponse)
    def update_rule_applicability(
        rule_id: int,
        payload: RuleApplicabilityUpdate,
        _: AuthContext = Depends(require_permission(Permission.RULES_EDIT)),
    ) -> RuleResponse:
        with session_factory.begin() as session:
            rule = session.get(AuditRule, rule_id)
            if rule is None:
                raise ApiError(404, "rule_not_found", "Audit rule does not exist")
            apply_rule_applicability(
                rule,
                _manual_applicability(
                    session, payload.applicability_scope, payload.document_types
                ),
            )
            session.flush()
            return _rule_response(rule)

    @app.delete("/api/rules/{rule_id}", status_code=204)
    def delete_rule(
        rule_id: int,
        _: AuthContext = Depends(require_permission(Permission.RULES_EDIT)),
    ) -> None:
        with session_factory.begin() as session:
            rule = session.get(AuditRule, rule_id)
            if rule is None:
                raise ApiError(404, "rule_not_found", "Audit rule does not exist")
            session.delete(rule)
        try:
            rebuild_rag_index()
        except Exception as exc:
            logger.exception("Could not rebuild RAG index after rule deletion")
            raise ApiError(
                503, "rag_index_error", "Rule deleted, but RAG index rebuild failed"
            ) from exc

    @app.get("/api/legal-acts", response_model=list[LegalActResponse])
    def list_legal_acts(
        response: Response,
        search: str | None = None,
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        _: AuthContext = Depends(
            require_any_permission(Permission.LEGAL_ACTS_READ, Permission.AUDIT_RUN)
        ),
    ) -> list[LegalActResponse]:
        with session_factory() as session:
            statement = select(LegalAct)
            if search:
                pattern = f"%{search}%"
                statement = statement.where(
                    (LegalAct.code.ilike(pattern)) | (LegalAct.title.ilike(pattern))
                )
            _set_total_count(session, response, statement)
            statement = statement.order_by(LegalAct.id).offset(offset).limit(limit)
            return [
                LegalActResponse.model_validate(item)
                for item in session.scalars(statement).all()
            ]

    @app.get("/api/legal-acts/{legal_act_id}", response_model=LegalActDetailResponse)
    def get_legal_act(
        legal_act_id: int,
        _: AuthContext = Depends(
            require_any_permission(Permission.LEGAL_ACTS_READ, Permission.AUDIT_RUN)
        ),
    ) -> LegalActDetailResponse:
        with session_factory() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            if legal_act is None:
                raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
            return LegalActDetailResponse.model_validate(legal_act)

    @app.get(
        "/api/legal-acts/{legal_act_id}/diagnostics",
        response_model=LegalActDiagnosticsResponse,
    )
    def get_legal_act_diagnostics(
        legal_act_id: int,
        _: AuthContext = Depends(require_permission(Permission.LEGAL_ACTS_READ)),
    ) -> LegalActDiagnosticsResponse:
        with session_factory() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            if legal_act is None:
                raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
            results = session.scalars(
                select(RuleExtractionResult)
                .where(RuleExtractionResult.legal_act_id == legal_act_id)
                .order_by(RuleExtractionResult.id)
            ).all()
            return LegalActDiagnosticsResponse(
                legal_act_id=legal_act.id,
                processing_status=legal_act.processing_status,
                chunks_total=legal_act.chunks_total,
                chunks_processed=legal_act.chunks_processed,
                rules_accepted=legal_act.rules_accepted,
                rules_rejected=legal_act.rules_rejected,
                diagnostics=[
                    RuleExtractionDiagnosticResponse.model_validate(result)
                    for result in results
                ],
            )

    @app.post("/api/legal-acts", response_model=LegalActResponse, status_code=201)
    def create_legal_act(
        payload: LegalActCreate,
        _: AuthContext = Depends(require_permission(Permission.LEGAL_ACTS_EDIT)),
    ) -> LegalActResponse:
        with session_factory.begin() as session:
            _require_free_legal_act_code(session, payload.code)
            values = payload.model_dump()
            values["article_text"] = normalize_source_text(values["article_text"])
            values["document_types"] = _active_document_types(
                session, values["document_types"]
            )
            legal_act = LegalAct(**values)
            session.add(legal_act)
            session.flush()
            response = LegalActResponse.model_validate(legal_act)
            _rebuild_after_mutation(rebuild_rag_index)
            return response

    @app.post(
        "/api/legal-acts/upload",
        response_model=LegalActResponse,
        status_code=201,
        responses={202: {"model": LegalActEnqueueResponse}},
    )
    async def upload_legal_act(
        file: UploadFile = File(...),
        code: str = Form(...),
        title: str = Form(...),
        number: str | None = Form(default=None),
        source_url: str | None = Form(default=None),
        document_types: str | None = Form(default=None),
        background: bool = Query(default=False),
        auth: AuthContext = Depends(require_permission(Permission.LEGAL_ACTS_EDIT)),
    ):
        try:
            path, _ = await store_upload(file, config.upload_dir, config.max_upload_bytes)
        except ValueError as exc:
            raise ApiError(413, "document_too_large", str(exc)) from exc
        try:
            parsed = parse_document(path, max_size_bytes=config.max_upload_bytes)
        except DocumentParserError as exc:
            raise parser_error(exc) from exc
        finally:
            # The text is stored in the database, so the uploaded file is not needed.
            path.unlink(missing_ok=True)
        if parsed.source.format != "txt":
            raise ApiError(415, "unsupported_legal_act_format", "Legal acts must be TXT files")
        if not parsed.text.strip():
            raise _empty_document_error()
        logger.info(
            "Upload legal act: code='%s', title='%s', number='%s', background=%s",
            code, title, number, background,
        )
        with session_factory.begin() as session:
            _require_free_legal_act_code(session, code)
            legal_act = LegalAct(
                code=code,
                title=title,
                number=number,
                source_url=source_url,
                article_text=normalize_source_text(parsed.text),
                processing_status="queued" if background else "uploaded",
                document_types=_active_document_types(
                    session,
                    [
                        item.strip()
                        for item in (document_types or "").split(",")
                        if item.strip()
                    ],
                ),
            )
            session.add(legal_act)
            session.flush()
            legal_act_id = legal_act.id
        if background:
            job = job_repository.enqueue(
                job_type=JobType.LEGAL_ACT_EXTRACT,
                target_type=JobTargetType.LEGAL_ACT,
                target_id=legal_act_id,
                target_title=title,
                created_by_user_id=auth.user.id,
                payload={"only_failed": False},
            )
            job_resp = await run_in_threadpool(_finish_enqueue, job, auth)
            with session_factory() as session:
                act_resp = LegalActResponse.model_validate(session.get(LegalAct, legal_act_id))
            return JSONResponse(
                status_code=202,
                content=LegalActEnqueueResponse(
                    legal_act=act_resp,
                    job=job_resp,
                ).model_dump(mode="json"),
            )
        logger.info("Saved legal act id=%d. Extracting rules...", legal_act_id)
        # Model and index calls block, so they must not stop the event loop.
        await run_in_threadpool(process_legal_act, legal_act_id)
        await run_in_threadpool(_rebuild_after_mutation, rebuild_rag_index)
        with session_factory() as session:
            return LegalActResponse.model_validate(session.get(LegalAct, legal_act_id))

    @app.post(
        "/api/legal-acts/{legal_act_id}/reprocess",
        response_model=LegalActResponse,
        responses={202: {"model": JobResponse}},
    )
    def reprocess_legal_act(
        legal_act_id: int,
        only_failed: bool = Query(default=False),
        chunk_id: str | None = Query(default=None),
        background: bool = Query(default=False),
        auth: AuthContext = Depends(require_permission(Permission.LEGAL_ACTS_EDIT)),
    ):
        with session_factory() as session:
            act = session.get(LegalAct, legal_act_id)
            if act is None:
                raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
            act_title = act.title
        if background:
            payload: dict[str, object] = {"only_failed": only_failed}
            if chunk_id:
                payload["chunk_id"] = chunk_id
            job = job_repository.enqueue(
                job_type=JobType.LEGAL_ACT_EXTRACT,
                target_type=JobTargetType.LEGAL_ACT,
                target_id=legal_act_id,
                target_title=act_title,
                created_by_user_id=auth.user.id,
                payload=payload,
            )
            with session_factory.begin() as session:
                act_row = session.get(LegalAct, legal_act_id)
                if act_row is not None:
                    act_row.processing_status = "queued"
            return JSONResponse(
                status_code=202,
                content=_finish_enqueue(job, auth).model_dump(mode="json"),
            )
        process_legal_act(legal_act_id, only_failed=only_failed, target_chunk_id=chunk_id)
        _rebuild_after_mutation(rebuild_rag_index)
        with session_factory() as session:
            return LegalActResponse.model_validate(session.get(LegalAct, legal_act_id))

    @app.patch("/api/legal-acts/{legal_act_id}", response_model=LegalActResponse)
    def update_legal_act(
        legal_act_id: int,
        payload: LegalActUpdate,
        _: AuthContext = Depends(require_permission(Permission.LEGAL_ACTS_EDIT)),
    ) -> LegalActResponse:
        with session_factory.begin() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            if legal_act is None:
                raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
            if payload.code is not None and payload.code != legal_act.code:
                _require_free_legal_act_code(session, payload.code)
            for field, value in payload.model_dump(exclude_unset=True).items():
                if field == "article_text":
                    value = normalize_source_text(value)
                    # Rules quote the old text until the act is processed again.
                    if value != legal_act.article_text and legal_act.processing_status != "uploaded":
                        legal_act.processing_status = NEEDS_REPROCESSING
                if field == "document_types":
                    value = _active_document_types(session, value or [])
                setattr(legal_act, field, value)
            session.flush()
            if payload.document_types is not None:
                _refresh_generated_rule_applicability(
                    session,
                    legal_act,
                    min_confidence=document_processing.classification_min_confidence,
                )
            response = LegalActResponse.model_validate(legal_act)
        _rebuild_after_mutation(rebuild_rag_index)
        return response

    @app.delete("/api/legal-acts/{legal_act_id}", status_code=204)
    def delete_legal_act(
        legal_act_id: int,
        _: AuthContext = Depends(require_permission(Permission.LEGAL_ACTS_EDIT)),
    ) -> None:
        with session_factory.begin() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            if legal_act is None:
                raise ApiError(404, "legal_act_not_found", "Legal act does not exist")
            rule_ids = session.scalars(
                select(AuditRule.id).where(AuditRule.legal_act_id == legal_act_id)
            ).all()
            if rule_ids:
                session.execute(
                    update(AuditFinding)
                    .where(AuditFinding.rule_id.in_(rule_ids))
                    .values(rule_id=None)
                )
            session.execute(
                update(AuditFinding)
                .where(AuditFinding.legal_act_id == legal_act_id)
                .values(legal_act_id=None)
            )
            session.execute(
                delete(AuditRule).where(AuditRule.legal_act_id == legal_act_id)
            )
            session.delete(legal_act)
        _rebuild_after_mutation(rebuild_rag_index)

    return app


def _error_response(request, status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        headers={"X-Request-ID": getattr(request.state, "request_id", "")},
    )


def _validation_message(errors) -> str:
    """Name the field and the problem without internal details of the server."""
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in errors
    )


def _set_total_count(session: Session, response: Response, statement) -> None:
    """The body stays a plain list; a paginated client reads the total from a header."""
    total = session.scalar(select(func.count()).select_from(statement.subquery()))
    response.headers["X-Total-Count"] = str(total)


def _remove_upload(file_path: Path, upload_dir: Path) -> None:
    """Delete only inside the upload directory; a leftover file does not fail the request."""
    if not file_path.resolve().is_relative_to(upload_dir.resolve()):
        logger.warning("Document file outside the upload directory was kept")
        return
    try:
        file_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not delete a document file: %s", type(exc).__name__)


def _require_valid_severity(severity: str) -> None:
    if severity not in {item.value for item in AuditSeverity}:
        raise ApiError(422, "invalid_severity", "Unsupported severity")


def _require_active_rule_types(rule: AuditRule) -> None:
    """A deactivated type keeps its links, so enabling such a rule would bypass the deactivation."""
    if rule.applicability_scope != ApplicabilityScope.TYPED.value or not rule.document_types:
        return
    if not any(item.is_active for item in rule.document_types):
        codes = ", ".join(item.code for item in rule.document_types)
        raise ApiError(
            409,
            "rule_document_types_inactive",
            f"All document types of the rule are deactivated: {codes}. "
            "Change its applicability or reactivate a type first",
        )


def _can_access_document(document: Document, auth: AuthContext) -> bool:
    if Permission.DOCUMENTS_READ_ALL in auth.permissions:
        return True
    return document.user_id is not None and document.user_id == auth.user.id


def _require_document_access(document: Document | None, auth: AuthContext) -> Document:
    """Hide inaccessible documents behind 404 to prevent IDOR enumeration."""
    if document is None or not _can_access_document(document, auth):
        raise ApiError(404, "document_not_found", "Document does not exist")
    return document


def _require_report_access(report: AuditReport | None, auth: AuthContext) -> AuditReport:
    if report is None or report.document is None or not _can_access_document(report.document, auth):
        raise ApiError(404, "report_not_found", "Audit report does not exist")
    return report


def _resolution_response(resolution: AuditResolution) -> ResolutionResponse:
    return ResolutionResponse(
        id=resolution.id,
        report_id=resolution.report_id,
        author_id=resolution.author_id,
        author_name=resolution.author_name,
        decision=resolution.decision,
        comment=resolution.comment,
        created_at=resolution.created_at,
    )


def _owner_display_name(document: Document) -> str | None:
    if document.owner is None:
        return None
    return document.owner.full_name or document.owner.username


def _report_response(report: AuditReport) -> ReportResponse:
    summary = _parse_summary(report.summary)
    contexts = summary.get("rag_contexts", [])
    neural = summary.get("neural", {})
    latest_res = _resolution_response(report.resolutions[0]) if report.resolutions else None
    return ReportResponse(
        id=report.id,
        document_id=report.document_id,
        total_findings=report.total_findings,
        critical_count=report.critical_count,
        high_count=report.high_count,
        medium_count=report.medium_count,
        low_count=report.low_count,
        summary=summary,
        created_at=report.created_at,
        findings=[
            FindingResponse(
                id=finding.id,
                rule_id=finding.rule_id,
                legal_act_id=finding.legal_act_id,
                severity=finding.severity,
                description=finding.description,
                start_char=finding.start_char,
                end_char=finding.end_char,
                quote=finding.quote,
                recommendation=finding.recommendation,
                source_context=contexts[index] if index < len(contexts) else None,
                finding_key=finding.finding_key,
                rule_code=finding.rule_code,
                rule_name=finding.rule_name,
                legal_act_code=finding.legal_act_code,
                legal_act_title=finding.legal_act_title,
                norm_quote=finding.norm_quote,
                statement_text=finding.statement_text,
                evaluation_mode=finding.evaluation_mode,
            )
            for index, finding in enumerate(report.findings)
        ],
        neural_status=neural.get("status", "not_requested"),
        neural_analyses=neural.get("analyses", []),
        selection=summary.get("selection"),
        latest_resolution=latest_res,
    )


def _document_response(document: Document) -> DocumentResponse:
    classification = stored_classification(document)
    return DocumentResponse(
        id=document.id,
        title=document.title,
        file_type=document.file_type,
        status=document.status,
        owner_id=document.user_id,
        owner_name=_owner_display_name(document),
        classified_type=document.classified_type,
        classification_status=document.classification_status or CLASSIFICATION_PENDING,
        classification_confidence=document.classification_confidence,
        classification_source=document.classification_source,
        confirmed_document_types=list(classification.confirmed_document_types),
        candidate_document_types=[
            item.as_dict() for item in classification.candidate_types
        ],
        automatic_classification=(
            json.loads(document.classification_auto)
            if document.classification_auto
            else None
        ),
        needs_configuration=(
            classification.status is not ClassificationStatus.CLASSIFIED
        ),
        created_at=document.created_at,
        latest_report=_latest_report_summary(document),
    )


def _latest_report_summary(document: Document) -> LatestReportSummary | None:
    """Summarize the newest report so a document list needs no request per document."""
    session = object_session(document)
    if session is None:
        return None
    report = session.scalar(
        select(AuditReport)
        .options(selectinload(AuditReport.resolutions))
        .where(AuditReport.document_id == document.id)
        .order_by(AuditReport.created_at.desc(), AuditReport.id.desc())
        .limit(1)
    )
    if report is None:
        return None
    latest_res = _resolution_response(report.resolutions[0]) if report.resolutions else None
    return LatestReportSummary(
        id=report.id,
        total_findings=report.total_findings,
        critical_count=report.critical_count,
        high_count=report.high_count,
        medium_count=report.medium_count,
        low_count=report.low_count,
        created_at=report.created_at,
        latest_resolution=latest_res,
    )


def _save_document_type(
    session: Session, code: str, name: str, description: str
) -> DocumentType:
    """Add a type or bring back a deactivated one under the same stable code."""
    if code == "unknown":
        raise ApiError(
            422,
            "reserved_document_type",
            "'unknown' is a classification state, not a document type",
        )
    document_type = session.get(DocumentType, code)
    if document_type is not None and document_type.is_active:
        raise ApiError(409, "document_type_conflict", "Document type already exists")
    if document_type is None:
        document_type = DocumentType(code=code)
        session.add(document_type)
    document_type.name = name
    document_type.description = description
    document_type.is_active = True
    return document_type


def _require_free_legal_act_code(session: Session, code: str) -> None:
    if session.scalar(select(LegalAct.id).where(LegalAct.code == code)) is not None:
        raise ApiError(409, "legal_act_conflict", f"Legal act code already exists: {code}")


def _empty_document_error() -> ApiError:
    return ApiError(400, "empty_document", "The document contains no text")


def _pending_suggestion(session: Session, suggestion_id: int) -> DocumentTypeSuggestion:
    suggestion = session.get(DocumentTypeSuggestion, suggestion_id)
    if suggestion is None:
        raise ApiError(
            404, "document_type_suggestion_not_found", "Suggestion does not exist"
        )
    if suggestion.status != "pending":
        raise ApiError(
            409, "document_type_suggestion_closed", "Suggestion was already decided"
        )
    return suggestion


def _classification_error(error: ClassificationModelError) -> ApiError:
    return _model_failure(
        error,
        ApiError(503, "classification_model_error", f"Document type is not known: {error}"),
    )


def _model_failure(error: BaseException | None, fallback: ApiError) -> ApiError:
    """Report a limit or a timeout separately: the client can repeat the same request."""
    while error is not None:
        if isinstance(error, ModelRateLimited):
            return ApiError(
                429, "model_rate_limited", "Model request limit reached; try again in a minute"
            )
        if isinstance(error, ModelRequestTimeout):
            return ApiError(504, "model_timeout", "The model did not respond in time; try again")
        error = error.__cause__
    return fallback


def _document_type_dependencies(session: Session, code: str) -> list[str]:
    dependencies = []
    if session.scalar(
        select(func.count())
        .select_from(rule_document_types)
        .join(AuditRule, AuditRule.id == rule_document_types.c.rule_id)
        .where(
            rule_document_types.c.document_type_code == code,
            AuditRule.is_active.is_(True),
        )
    ):
        dependencies.append("active rules")
    if session.scalar(
        select(func.count())
        .select_from(document_confirmed_types)
        .where(document_confirmed_types.c.document_type_code == code)
    ):
        dependencies.append("documents")
    if session.scalar(
        select(func.count())
        .select_from(legal_act_document_types)
        .where(legal_act_document_types.c.document_type_code == code)
    ):
        dependencies.append("legal acts")
    return dependencies


def _refresh_generated_rule_applicability(
    session: Session, legal_act: LegalAct, *, min_confidence: float
) -> None:
    """Update rules derived from the act; manual decisions stay as they are."""
    for rule in legal_act.rules:
        if rule.is_generated and rule.applicability_source in (
            SOURCE_LEGAL_ACT,
            SOURCE_LLM,
            SOURCE_MIGRATION,
        ):
            apply_rule_applicability(
                rule,
                generated_rule_applicability(
                    session,
                    legal_act,
                    rule.applicability_auto,
                    min_confidence=min_confidence,
                ),
            )


def _require_current_schema(engine) -> None:
    """``create_all`` cannot add columns, so report an outdated database at startup."""
    inspector = inspect_schema(engine)
    columns = {item["name"] for item in inspector.get_columns("audit_rules")}
    finding_columns = {
        item["name"] for item in inspector.get_columns("audit_findings")
    }
    document_columns = {
        item["name"] for item in inspector.get_columns("documents")
    }
    user_columns = {
        item["name"] for item in inspector.get_columns("users")
    }
    if (
        "subject" not in columns
        or "applicability_auto" not in columns
        or "finding_key" not in finding_columns
        or "evaluation_mode" not in finding_columns
        or "statements_version" not in document_columns
        or "is_super_admin" not in user_columns
        or "must_change_password" not in user_columns
        or not inspector.has_table("document_statements")
        or not inspector.has_table("groups")
        or not inspector.has_table("user_sessions")
        or not inspector.has_table("audit_resolutions")
        or not inspector.has_table("auth_audit_log")
        or not inspector.has_table("background_jobs")
        or not inspector.has_table("provider_rate_limits")
    ):
        raise RuntimeError(
            "The database schema is outdated. Back it up and run "
            "'alembic upgrade head' (for a database that has no alembic_version table, "
            "run 'alembic stamp 0005_rule_publication_metadata' first)."
        )


def _selection_config(
    session_factory, selection: AuditSelectionRequest | None
) -> SelectionConfig:
    """Reject identifiers that do not exist instead of silently ignoring them."""
    selection = selection or AuditSelectionRequest()
    rule_ids = {*selection.included_rule_ids, *selection.excluded_rule_ids}
    with session_factory() as session:
        known_rules = set(
            session.scalars(select(AuditRule.id).where(AuditRule.id.in_(rule_ids))).all()
        )
        known_acts = set(
            session.scalars(
                select(LegalAct.id).where(LegalAct.id.in_(selection.legal_act_ids))
            ).all()
        )
    if missing := rule_ids - known_rules:
        raise ApiError(422, "unknown_rule", f"Unknown rules: {sorted(missing)}")
    if missing := set(selection.legal_act_ids) - known_acts:
        raise ApiError(422, "unknown_legal_act", f"Unknown legal acts: {sorted(missing)}")
    try:
        return SelectionConfig(
            mode=SelectionMode(selection.selection_mode),
            legal_act_ids=frozenset(selection.legal_act_ids),
            included_rule_ids=frozenset(selection.included_rule_ids),
            excluded_rule_ids=frozenset(selection.excluded_rule_ids),
            confirm_all=selection.confirm_all,
        )
    except InvalidSelection as exc:
        raise ApiError(422, "all_mode_not_confirmed", str(exc)) from exc


def _selection_error(resolution: ResolutionResult) -> ApiError:
    warnings = ", ".join(item.value for item in resolution.warnings)
    if resolution.status is ResolutionStatus.NO_APPLICABLE_RULES:
        return ApiError(409, "no_applicable_rules", f"No rules apply: {warnings}")
    return ApiError(
        409,
        "audit_configuration_required",
        f"Confirm the document type or select rules: {warnings}",
    )


def _active_document_types(session: Session, codes: list[str]) -> list[DocumentType]:
    rows = []
    for code in dict.fromkeys(codes):
        row = session.get(DocumentType, code)
        if row is None or not row.is_active:
            raise ApiError(
                422, "unknown_document_type", f"Unknown or inactive document type: {code}"
            )
        rows.append(row)
    return rows


def _manual_applicability(
    session: Session, scope: str | None, codes: list[str]
) -> RuleApplicability:
    """A rule without a type applies everywhere, as manual rules always have."""
    types = _active_document_types(session, codes)
    try:
        resolved = ApplicabilityScope(
            scope
            or (ApplicabilityScope.TYPED if types else ApplicabilityScope.UNIVERSAL)
        )
    except ValueError as exc:
        raise ApiError(
            422, "invalid_applicability_scope", "Unsupported applicability scope"
        ) from exc
    if (resolved is ApplicabilityScope.TYPED) != bool(types):
        raise ApiError(
            422,
            "invalid_applicability_scope",
            "Document types are required for the typed scope and only allowed for it",
        )
    return RuleApplicability(resolved, tuple(types), 1.0, SOURCE_MANUAL)


def _statement_response(statement: DocumentStatement) -> DocumentStatementResponse:
    constraint_json = (
        json.loads(statement.constraint_json) if statement.constraint_json else None
    )
    return DocumentStatementResponse(
        id=statement.id,
        subject=statement.subject,
        statement_text=statement.statement_text,
        constraint_json=constraint_json,
        source_quote=statement.source_quote,
        start_char=statement.start_char,
        end_char=statement.end_char,
        prompt_version=statement.prompt_version,
    )


def _rule_response(rule: AuditRule) -> RuleResponse:
    constraint_json = json.loads(rule.constraint_json) if rule.constraint_json else None
    raw_auto = json.loads(rule.applicability_auto) if rule.applicability_auto else None
    automatic_applicability = (
        {
            key: raw_auto[key]
            for key in ("scope", "document_types", "confidence")
            if key in raw_auto
        }
        if isinstance(raw_auto, dict) and "scope" in raw_auto
        else None
    )
    return RuleResponse(
        id=rule.id,
        rule_code=rule.rule_code,
        subject=rule.subject,
        constraint_text=rule.constraint_text,
        constraint_json=constraint_json,
        condition=rule.condition,
        applicability_scope=rule.applicability_scope,
        document_types=[item.code for item in rule.document_types],
        applicability_confidence=rule.applicability_confidence,
        applicability_source=rule.applicability_source,
        automatic_applicability=automatic_applicability,
        severity=rule.severity,
        is_active=rule.is_active,
        legal_act_id=rule.legal_act_id,
        is_generated=rule.is_generated,
        source_quote=rule.source_quote,
        source_location=rule.source_location,
        source_start=rule.source_start,
        source_end=rule.source_end,
    )


def _parse_parameters(value: str | None) -> dict:
    if not value:
        return {}
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ApiError(500, "invalid_rule_parameters", "Stored parameters are invalid")
    return parsed


def _parse_summary(value: str) -> dict:
    try:
        parsed = json.loads(value) if value else {}
    except json.JSONDecodeError as exc:
        logger.error("Invalid report summary for persisted report")
        raise ApiError(500, "invalid_report_summary", "Stored report is invalid") from exc
    if not isinstance(parsed, dict):
        raise ApiError(500, "invalid_report_summary", "Stored report is invalid")
    return parsed


def _rebuild_after_mutation(rebuild: Callable[[], None]) -> None:
    try:
        rebuild()
    except Exception as exc:
        logger.exception("Could not rebuild RAG index after legal-act mutation")
        raise ApiError(
            503, "rag_index_error", "Legal act saved, but RAG index rebuild failed"
        ) from exc
