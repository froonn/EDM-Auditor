"""Background job handlers, error mapping, and standalone worker runtime."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from edm_auditor.applicability import InvalidSelection, SelectionConfig, SelectionMode
from edm_auditor.audit_engine import (
    AuditEngine,
    ChunkedStatementExtractor,
    LLMInterpreter,
)
from edm_auditor.audit_engine.matching import RuleMatcher
from edm_auditor.audit_engine.neural_errors import AuditModelError, DocumentTooLargeForAudit
from edm_auditor.audit_engine.persistence import AuditPersistence, AuditSelectionRequired
from edm_auditor.classification import (
    ClassificationModelError,
    DocumentClassifier,
)
from edm_auditor.classification.store import DocumentClassificationService
from edm_auditor.database.enums import DocumentStatus, JobStatus, JobTargetType, JobType
from edm_auditor.database.models import (
    AuditReport,
    BackgroundJob,
    Document,
    LegalAct,
    RuleExtractionResult,
)
from edm_auditor.legal_structure import STRUCTURE_VERSION
from edm_auditor.model_config import ModelSettings
from edm_auditor.model_providers import (
    ModelRateLimited,
    ModelRequestTimeout,
    create_document_classification_provider,
    create_embedding_provider,
    create_entity_extraction_provider,
    create_llm_provider,
    create_rule_extraction_provider,
)
from edm_auditor.rag import (
    DatabaseIndexSourceLoader,
    PgVectorStore,
    RAGIndexer,
    RAGSearch,
    SQLiteVectorStore,
)

from .context import JobContext
from .legal_act_processor import LegalActProcessor
from .worker import JobHandler

logger = logging.getLogger("edm_auditor.jobs.handlers")


def map_job_error(exc: Exception) -> tuple[str, str]:
    """Convert domain/provider exceptions into stable machine codes and messages."""
    from edm_auditor.api.errors import ApiError

    if isinstance(exc, ApiError):
        return exc.code[:64], exc.message[:4000]
    if isinstance(exc, DocumentTooLargeForAudit):
        return "document_too_large_for_audit", str(exc)
    if isinstance(exc, AuditSelectionRequired):
        return "audit_configuration_required", str(exc)
    if isinstance(exc, LookupError):
        return "not_found", str(exc)

    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ModelRateLimited):
            return (
                "model_rate_limited",
                "Model request limit reached; try again in a minute",
            )
        if isinstance(cause, ModelRequestTimeout):
            return (
                "model_timeout",
                "The model did not respond in time; try again",
            )
        cause = cause.__cause__

    if isinstance(exc, ClassificationModelError):
        return "classification_model_error", str(exc)
    if isinstance(exc, AuditModelError):
        return "model_provider_error", str(exc)
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.strip():
        return code[:64], str(exc) or type(exc).__name__
    return "job_failed", str(exc) or type(exc).__name__


def selection_config_from_payload(payload: dict[str, Any]) -> SelectionConfig | None:
    raw = payload.get("selection")
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        return SelectionConfig(
            mode=SelectionMode(str(raw.get("selection_mode", "automatic"))),
            legal_act_ids=frozenset(int(x) for x in raw.get("legal_act_ids", [])),
            included_rule_ids=frozenset(int(x) for x in raw.get("included_rule_ids", [])),
            excluded_rule_ids=frozenset(int(x) for x in raw.get("excluded_rule_ids", [])),
            confirm_all=bool(raw.get("confirm_all", False)),
        )
    except (ValueError, TypeError, InvalidSelection) as exc:
        raise ValueError(f"Invalid audit selection payload: {exc}") from exc


def reset_target_after_terminal_interrupt(
    session_factory: Callable[[], Session],
    job: BackgroundJob,
) -> None:
    """Ensure documents/legal acts do not remain stuck in queued/processing after cancel or crash."""
    with session_factory.begin() as session:
        if job.target_type == JobTargetType.DOCUMENT.value:
            doc = session.get(Document, job.target_id)
            if doc is not None and doc.status == DocumentStatus.PROCESSING.value:
                if job.status == JobStatus.CANCELLED.value:
                    has_reports = (
                        session.scalar(
                            select(func.count())
                            .select_from(AuditReport)
                            .where(AuditReport.document_id == doc.id)
                        )
                        or 0
                    ) > 0
                    doc.status = (
                        DocumentStatus.AUDITED.value
                        if has_reports
                        else DocumentStatus.UPLOADED.value
                    )
                else:
                    doc.status = DocumentStatus.ERROR.value
        elif job.target_type == JobTargetType.LEGAL_ACT.value:
            act = session.get(LegalAct, job.target_id)
            if act is not None and act.processing_status in {"queued", "processing"}:
                processed = (
                    session.scalar(
                        select(func.count())
                        .select_from(RuleExtractionResult)
                        .where(
                            RuleExtractionResult.legal_act_id == act.id,
                            RuleExtractionResult.status.in_(["accepted", "partial"]),
                        )
                    )
                    or 0
                )
                if processed > 0:
                    act.processing_status = "partial"
                elif job.status == JobStatus.CANCELLED.value:
                    act.processing_status = "uploaded"
                else:
                    act.processing_status = "failed"


def build_job_handlers(
    *,
    session_factory: Callable[[], Session],
    legal_act_processor: LegalActProcessor,
    rebuild_rag_index: Callable[[], None],
    audit_persistence_factory: Callable[[], AuditPersistence],
    ensure_classified: Callable[[int], None],
    chunker_provider: Callable[[], Callable[..., Any]] | None = None,
) -> dict[str, JobHandler]:
    """Create the map of background job handlers used by both API and standalone worker."""

    def handle_legal_act_extract(
        job: BackgroundJob, payload: dict[str, Any], ctx: JobContext
    ) -> dict[str, Any]:
        only_failed = bool(payload.get("only_failed", False))
        chunk_id = payload.get("chunk_id")
        target_chunk_id = str(chunk_id) if isinstance(chunk_id, str) and chunk_id else None
        chunker = chunker_provider() if chunker_provider is not None else None
        return legal_act_processor.process(
            job.target_id,
            only_failed=only_failed,
            target_chunk_id=target_chunk_id,
            job_context=ctx,
            rebuild_rag_index=rebuild_rag_index,
            chunker=chunker,
        )

    def handle_document_audit(
        job: BackgroundJob, payload: dict[str, Any], ctx: JobContext
    ) -> dict[str, Any]:
        ctx.report_progress(
            current=0,
            total=1,
            stage="preparing_audit",
            message="Подготовка документа и правил к аудиту",
        )
        ensure_classified(job.target_id)
        selection = selection_config_from_payload(payload)
        report = audit_persistence_factory().audit_document(
            job.target_id,
            selection,
            job_context=ctx,
        )
        return {
            "report_id": report.id,
            "document_id": report.document_id,
            "total_findings": report.total_findings,
            "status": "audited",
        }

    def handle_document_statements_extract(
        job: BackgroundJob, payload: dict[str, Any], ctx: JobContext
    ) -> dict[str, Any]:
        force = bool(payload.get("force", False))
        statements = audit_persistence_factory().extract_document_statements(
            job.target_id,
            force=force,
            job_context=ctx,
        )
        return {
            "document_id": job.target_id,
            "statements_count": len(statements),
        }

    return {
        JobType.LEGAL_ACT_EXTRACT.value: handle_legal_act_extract,
        JobType.DOCUMENT_AUDIT.value: handle_document_audit,
        JobType.DOCUMENT_STATEMENTS_EXTRACT.value: handle_document_statements_extract,
    }


def build_standalone_handlers(
    settings: Any,
    session_factory: Callable[[], Session],
    bound_engine: Any,
) -> dict[str, JobHandler]:
    """Instantiate model providers and handlers for the standalone worker process."""
    from edm_auditor.applicability import RagCandidate

    use_pgvector = bound_engine is not None and bound_engine.dialect.name == "postgresql"
    model_settings = ModelSettings.from_toml(
        settings.model_config,
        source_language=settings.source_language,
    )
    if model_settings.extractor is None:
        raise ValueError("configured model preset must declare an online extractor")

    llm_provider = create_llm_provider(model_settings.llm)
    neural_interpreter = LLMInterpreter(llm_provider)
    entity_provider = create_entity_extraction_provider(model_settings.extractor)
    doc_proc = model_settings.document_processing
    statement_extractor = ChunkedStatementExtractor(
        entity_provider,
        max_chars=doc_proc.entity_chunk_max_chars,
        overlap_chars=doc_proc.entity_chunk_overlap_chars,
        max_chunks=doc_proc.entity_max_chunks,
        delay_seconds=model_settings.extractor.inter_chunk_delay_seconds,
        source_language=model_settings.processing.source_language,
        prompt_version=doc_proc.statement_prompt_version,
    )
    rule_extractor = create_rule_extraction_provider(model_settings.extractor)
    classification = DocumentClassificationService(
        session_factory,
        DocumentClassifier(
            create_document_classification_provider(model_settings.extractor),
            min_confidence=doc_proc.classification_min_confidence,
            head_chars=doc_proc.classification_head_chars,
            tail_chars=doc_proc.classification_tail_chars,
        ),
    )

    def rebuild_rag_index() -> None:
        refreshed = ModelSettings.from_toml(
            settings.model_config,
            preset_name=None,
            source_language=settings.source_language,
        )
        provider = create_embedding_provider(refreshed.embedding)
        sources = DatabaseIndexSourceLoader(session_factory).load()
        if use_pgvector:
            store = PgVectorStore(
                bound_engine,
                embedding_model=provider.model_name,
                dimension=provider.dimension,
                chunking_version=STRUCTURE_VERSION,
                check_metadata=False,
            )
            RAGIndexer(
                store,
                provider,
                max_chars=refreshed.processing.chunking.max_chars,
                overlap_chars=refreshed.processing.chunking.overlap_chars,
            ).build(sources)
        else:
            RAGIndexer(
                SQLiteVectorStore(
                    ":memory:",
                    embedding_model=provider.model_name,
                    dimension=provider.dimension,
                    chunking_version=STRUCTURE_VERSION,
                ),
                provider,
                max_chars=refreshed.processing.chunking.max_chars,
                overlap_chars=refreshed.processing.chunking.overlap_chars,
            ).build_atomic(sources, settings.rag_index_path)

    def rag_recommendations(text: str) -> list[RagCandidate]:
        if use_pgvector:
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
                text[:2000], k=5, active_rules_only=True
            )
        else:
            if not settings.rag_index_path.exists():
                return []
            embedding = create_embedding_provider(model_settings.embedding)
            store = SQLiteVectorStore(
                settings.rag_index_path,
                embedding_model=embedding.model_name,
                dimension=embedding.dimension,
                chunking_version=STRUCTURE_VERSION,
            )
            results = RAGSearch(store, embedding).search(text[:2000], k=5)
        return [
            RagCandidate(
                legal_act_id=result.chunk.legal_act_id,
                rule_id=result.chunk.rule_id,
                score=result.score,
                threshold=0.5,
            )
            for result in results
        ]

    def audit_persistence_factory() -> AuditPersistence:
        embedding_provider = create_embedding_provider(model_settings.embedding)
        return AuditPersistence(
            session_factory,
            engine=AuditEngine(statement_extractor=statement_extractor),
            neural_interpreter=neural_interpreter,
            rag_recommender=rag_recommendations,
            statement_prompt_version=doc_proc.statement_prompt_version,
            rule_matcher=RuleMatcher(
                llm_provider, embedding_provider, model_settings.matching
            ),
        )

    return build_job_handlers(
        session_factory=session_factory,
        legal_act_processor=LegalActProcessor(
            session_factory, rule_extractor, model_settings
        ),
        rebuild_rag_index=rebuild_rag_index,
        audit_persistence_factory=audit_persistence_factory,
        ensure_classified=classification.ensure_classified,
    )
