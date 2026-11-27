"""Reusable incremental legal-act rule processor shared by sync API and background workers."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import logging
import time
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, selectinload

from edm_auditor.applicability.rule_scope import (
    SOURCE_MANUAL,
    apply_rule_applicability,
    generated_rule_applicability,
    split_generated_rule,
)
from edm_auditor.classification.store import document_type_options, record_type_suggestion
from edm_auditor.database.models import (
    AuditFinding,
    AuditRule,
    LegalAct,
    RuleExtractionResult,
)
from edm_auditor.legal_structure import chunk_legal_act, parse_legal_act
from edm_auditor.model_config import ModelSettings, detect_source_language
from edm_auditor.model_providers import (
    ModelRateLimited,
    ModelRequestTimeout,
    RuleExtractionProvider,
)
from edm_auditor.rule_validation import RuleValidationError, validate_generated_rule

from .context import JobCancelledError, JobContext

logger = logging.getLogger("edm_auditor.jobs.legal_act_processor")


def normalize_quote_key(quote: str) -> str:
    return " ".join(quote.split())


def modified_rule_fields(rule: AuditRule) -> set[str]:
    if not rule.applicability_auto:
        return set()
    try:
        parsed = json.loads(rule.applicability_auto)
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()
    fields = parsed.get("modified_fields") if isinstance(parsed, dict) else None
    if not isinstance(fields, list):
        return set()
    return {str(item) for item in fields if isinstance(item, str)}


def with_modified_fields(auto_json: str | None, modified: set[str]) -> str | None:
    if not modified:
        return auto_json
    try:
        parsed = json.loads(auto_json) if auto_json else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    parsed["modified_fields"] = sorted(modified)
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True)


def match_existing_generated_rule(
    existing_rules: list[AuditRule],
    matched_ids: set[int],
    *,
    location: str,
    quote_key: str,
    subject: str,
) -> AuditRule | None:
    candidates = [
        rule
        for rule in existing_rules
        if rule.id not in matched_ids
        and (rule.source_location or "") == location
        and normalize_quote_key(rule.source_quote or "") == quote_key
    ]
    if not candidates:
        return None
    for rule in candidates:
        if rule.subject == subject:
            return rule
    return candidates[0]


def _api_error(status_code: int, code: str, message: str):
    from edm_auditor.api.errors import ApiError

    return ApiError(status_code, code, message)


def _model_failure_error(error: BaseException | None, fallback):
    while error is not None:
        if isinstance(error, ModelRateLimited):
            return _api_error(
                429,
                "model_rate_limited",
                "Model request limit reached; try again in a minute",
            )
        if isinstance(error, ModelRequestTimeout):
            return _api_error(
                504,
                "model_timeout",
                "The model did not respond in time; try again",
            )
        error = error.__cause__
    return fallback


class LegalActProcessor:
    """Extract, validate, and incrementally publish rules for a legal act."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        rule_extractor: RuleExtractionProvider,
        model_settings: ModelSettings,
    ) -> None:
        self._session_factory = session_factory
        self._rule_extractor = rule_extractor
        self._model_settings = model_settings

    def process(
        self,
        legal_act_id: int,
        *,
        only_failed: bool = False,
        target_chunk_id: str | None = None,
        job_context: JobContext | None = None,
        rebuild_rag_index: Callable[[], None] | None = None,
        chunker: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Extract, validate, and publish generated rules while preserving manual edits."""
        with self._session_factory() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            if legal_act is None:
                raise _api_error(404, "legal_act_not_found", "Legal act does not exist")
            source_text = legal_act.article_text
            source_code = legal_act.code
            source_title = legal_act.title
            catalog = document_type_options(session)
            existing_diagnostics = {
                item.chunk_id: item.status
                for item in session.scalars(
                    select(RuleExtractionResult).where(
                        RuleExtractionResult.legal_act_id == legal_act_id
                    )
                ).all()
            }
        catalog_codes = {item.code for item in catalog}

        if job_context is not None:
            job_context.check_cancelled()
            job_context.report_progress(
                current=0,
                total=0,
                stage="parsing",
                message="Разбор структуры НПА на фрагменты",
            )

        source_language = self._model_settings.processing.source_language
        if source_language == "auto":
            source_language = detect_source_language(source_text)
        structure = parse_legal_act(source_text)
        active_chunker = chunker or chunk_legal_act
        chunks = active_chunker(
            structure,
            legal_act_id=legal_act_id,
            max_chars=self._model_settings.processing.chunking.max_chars,
        )
        partial_reprocess = only_failed or target_chunk_id is not None
        if target_chunk_id is not None:
            selected_chunk_ids = {target_chunk_id}
        elif only_failed:
            # Include failed/partial chunks AND chunks not yet processed (e.g. after cancellation).
            selected_chunk_ids = {
                chunk.chunk_id
                for chunk in chunks
                if existing_diagnostics.get(chunk.chunk_id) in {None, "failed", "partial"}
            }
        else:
            selected_chunk_ids = {chunk.chunk_id for chunk in chunks}

        selected_chunks = [
            (chunk_index, chunk)
            for chunk_index, chunk in enumerate(chunks)
            if chunk.chunk_id in selected_chunk_ids
        ]
        total_selected = len(selected_chunks)
        processing_version = self._model_settings.processing.processing_version

        with self._session_factory.begin() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            assert legal_act is not None
            legal_act.processing_status = "processing"
            legal_act.processing_version = processing_version
            legal_act.chunks_total = len(chunks)
            if not partial_reprocess:
                legal_act.chunks_processed = 0
                legal_act.rules_accepted = 0
                legal_act.rules_rejected = 0
                session.execute(
                    delete(RuleExtractionResult).where(
                        RuleExtractionResult.legal_act_id == legal_act_id
                    )
                )
            elif selected_chunk_ids:
                session.execute(
                    delete(RuleExtractionResult).where(
                        RuleExtractionResult.legal_act_id == legal_act_id,
                        RuleExtractionResult.chunk_id.in_(selected_chunk_ids),
                    )
                )

        if job_context is not None:
            job_context.report_progress(
                current=0,
                total=total_selected,
                stage="extracting_chunks",
                message=(
                    f"Извлечение правил: 0 из {total_selected} фрагментов"
                    if total_selected
                    else "Нет фрагментов для обработки"
                ),
            )

        matched_existing_ids: set[int] = set()
        seen_dedup_keys: set[str] = set()
        published_rule_counter = 0
        total_validated_count = 0
        provider_failures = 0
        model_failure: Exception | None = None
        called_chunks = 0
        cancelled = False

        try:
            for chunk_index, chunk in selected_chunks:
                if job_context is not None:
                    job_context.check_cancelled()
                if called_chunks:
                    delay = (
                        self._model_settings.extractor.inter_chunk_delay_seconds
                        if self._model_settings.extractor is not None
                        else 0.0
                    )
                    if delay:
                        if job_context is not None:
                            job_context.sleep(delay)
                        else:
                            time.sleep(delay)
                called_chunks += 1
                chunk_rules: list[dict[str, object]] = []
                chunk_error: RuleValidationError | None = None
                rejected_rules = 0
                first_rejection_code: str | None = None
                rejection_messages: list[str] = []
                skipped_messages: list[str] = []
                try:
                    if hasattr(self._rule_extractor, "last_skipped_norms"):
                        self._rule_extractor.last_skipped_norms = ()  # type: ignore[attr-defined]
                    raw_response = self._rule_extractor.extract_rules(
                        chunk.text,
                        source_language=source_language,
                        source_location=chunk.chunk_id,
                        document_types=catalog,
                        legal_act_title=source_title,
                        context=chunk.context_text,
                    )
                    if isinstance(raw_response, dict):
                        raw_extracted = raw_response.get("rules", ())
                        skipped_norms = raw_response.get("skipped_norms", ())
                    else:
                        raw_extracted = raw_response
                        skipped_norms = getattr(self._rule_extractor, "last_skipped_norms", ())
                    for skipped in skipped_norms or ():
                        if isinstance(skipped, dict):
                            s_quote = str(skipped.get("source_quote", "")).strip()
                            s_reason = str(skipped.get("reason", "")).strip()
                            if s_quote or s_reason:
                                skipped_messages.append(
                                    f"skipped: «{s_quote}» ({s_reason})"
                                    if s_quote and s_reason
                                    else f"skipped: {s_quote or s_reason}"
                                )
                    for item in raw_extracted:
                        try:
                            if not isinstance(item, dict):
                                raise RuleValidationError(
                                    "invalid_schema", "provider returned a non-object rule"
                                )
                            rule_fields, model_applicability, suggestion = split_generated_rule(
                                item, catalog_codes
                            )
                            normalized = validate_generated_rule(
                                rule_fields,
                                source_text=chunk.text,
                                source_language=source_language,
                                source_location=chunk.chunk_id,
                                index=len(chunk_rules) + rejected_rules + 1,
                            )
                        except (RuntimeError, ValueError, TypeError) as exc:
                            rejected_rules += 1
                            code = (
                                exc.code
                                if isinstance(exc, RuleValidationError)
                                else "invalid_schema"
                            )
                            if first_rejection_code is None:
                                first_rejection_code = code
                            rejection_messages.append(str(exc)[:300])
                            continue
                        normalized["source_start"] = chunk.start_char + normalized["source_start"]
                        normalized["source_end"] = chunk.start_char + normalized["source_end"]
                        normalized["source_location"] = structure.location(
                            normalized["source_start"], normalized["source_end"]
                        )
                        normalized["_chunk_id"] = chunk.chunk_id
                        normalized["_chunk_index"] = chunk_index
                        normalized["_applicability"] = model_applicability.to_json()
                        normalized["_suggestion"] = suggestion
                        chunk_rules.append(normalized)
                except JobCancelledError:
                    cancelled = True
                    raise
                except (RuntimeError, ValueError, TypeError) as exc:
                    provider_failures += 1
                    chunk_error = (
                        exc
                        if isinstance(exc, RuleValidationError)
                        else RuleValidationError("extraction_failed", type(exc).__name__)
                    )
                    if isinstance(exc, (ModelRateLimited, ModelRequestTimeout)):
                        model_failure = exc
                        chunk_error = RuleValidationError(
                            _model_failure_error(exc, _api_error(503, "", "")).code,
                            str(exc),
                        )

                if chunk_error is not None:
                    with self._session_factory.begin() as session:
                        session.add(
                            RuleExtractionResult(
                                legal_act_id=legal_act_id,
                                chunk_id=chunk.chunk_id,
                                status="failed",
                                error_code=chunk_error.code,
                                rules_total=len(chunk_rules) + rejected_rules,
                                processing_version=processing_version,
                                rules_accepted=len(chunk_rules),
                                rules_rejected=rejected_rules,
                                diagnostic_message="; ".join(
                                    [*rejection_messages, *skipped_messages]
                                )[:1000]
                                or str(chunk_error)[:1000],
                            )
                        )
                    if job_context is not None:
                        job_context.report_progress(
                            current=called_chunks,
                            total=total_selected,
                            stage="extracting_chunks",
                            message=f"Фрагмент {called_chunks}/{total_selected}: ошибка ({chunk_error.code})",
                        )
                    if model_failure is not None:
                        break
                    continue

                # Persist chunk diagnostic AND incrementally publish validated rules.
                total_validated_count += len(chunk_rules)
                duplicates_in_chunk = self._persist_chunk_checkpoint(
                    legal_act_id=legal_act_id,
                    source_code=source_code,
                    chunk_id=chunk.chunk_id,
                    chunk_rules=chunk_rules,
                    rejected_rules=rejected_rules,
                    first_rejection_code=first_rejection_code,
                    rejection_messages=rejection_messages,
                    skipped_messages=skipped_messages,
                    processing_version=processing_version,
                    matched_existing_ids=matched_existing_ids,
                    seen_dedup_keys=seen_dedup_keys,
                    start_rule_index=published_rule_counter,
                )
                published_rule_counter += len(chunk_rules)
                _ = duplicates_in_chunk

                if job_context is not None:
                    job_context.report_progress(
                        current=called_chunks,
                        total=total_selected,
                        stage="extracting_chunks",
                        message=f"Фрагмент {called_chunks} из {total_selected} ({chunk.chunk_id})",
                    )
        except JobCancelledError:
            cancelled = True
            summary = self._finalize_legal_act(
                legal_act_id=legal_act_id,
                total_chunks=len(chunks),
                partial_reprocess=True,
                provider_failures=provider_failures,
                model_failure=model_failure,
                matched_existing_ids=matched_existing_ids,
                cancelled=True,
            )
            if rebuild_rag_index is not None and summary["rules_accepted"] > 0:
                try:
                    rebuild_rag_index()
                except Exception:
                    logger.warning(
                        "RAG rebuild after legal-act cancellation failed for id=%s",
                        legal_act_id,
                        exc_info=True,
                    )
            raise JobCancelledError(
                f"Обработка НПА отменена ({summary['chunks_processed']} из {summary['chunks_total']} фрагментов)",
                result=summary,
            )

        summary = self._finalize_legal_act(
            legal_act_id=legal_act_id,
            total_chunks=len(chunks),
            partial_reprocess=partial_reprocess,
            provider_failures=provider_failures,
            model_failure=model_failure,
            matched_existing_ids=matched_existing_ids,
            cancelled=cancelled,
        )

        if model_failure is not None:
            raise _model_failure_error(
                model_failure,
                _api_error(503, "rule_extraction_error", "Online rule extraction failed"),
            )
        if provider_failures > 0 and total_validated_count == 0:
            raise _api_error(503, "rule_extraction_error", "Online rule extraction failed")

        if rebuild_rag_index is not None:
            if job_context is not None:
                job_context.report_progress(
                    current=total_selected,
                    total=total_selected,
                    stage="rebuilding_rag",
                    message="Обновление векторного индекса RAG",
                )
            rebuild_rag_index()

        return summary

    def _persist_chunk_checkpoint(
        self,
        *,
        legal_act_id: int,
        source_code: str,
        chunk_id: str,
        chunk_rules: list[dict[str, object]],
        rejected_rules: int,
        first_rejection_code: str | None,
        rejection_messages: list[str],
        skipped_messages: list[str],
        processing_version: str,
        matched_existing_ids: set[int],
        seen_dedup_keys: set[str],
        start_rule_index: int,
    ) -> int:
        duplicates = 0
        min_confidence = self._model_settings.document_processing.classification_min_confidence
        with self._session_factory.begin() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            assert legal_act is not None
            existing_generated = list(
                session.scalars(
                    select(AuditRule)
                    .options(selectinload(AuditRule.document_types))
                    .where(
                        AuditRule.legal_act_id == legal_act_id,
                        AuditRule.is_generated.is_(True),
                    )
                    .order_by(AuditRule.id)
                ).all()
            )
            accepted_in_chunk = 0
            for offset, generated in enumerate(chunk_rules, start=1):
                index = start_rule_index + offset
                constraint_json = generated["constraint_json"]
                constraint_json_text = (
                    json.dumps(constraint_json, ensure_ascii=False, sort_keys=True)
                    if constraint_json is not None
                    else None
                )
                norm_quote_key = normalize_quote_key(str(generated["source_quote"]))
                location_str = str(generated["source_location"])[:255]
                deduplication_key = hashlib.sha256(
                    f"{legal_act_id}|{location_str}|{norm_quote_key}|{generated['subject']}".encode(
                        "utf-8"
                    )
                ).hexdigest()
                if deduplication_key in seen_dedup_keys:
                    duplicates += 1
                    continue
                seen_dedup_keys.add(deduplication_key)
                accepted_in_chunk += 1

                matched_rule = match_existing_generated_rule(
                    existing_generated,
                    matched_existing_ids,
                    location=location_str,
                    quote_key=norm_quote_key,
                    subject=str(generated["subject"]),
                )
                if matched_rule is not None:
                    matched_existing_ids.add(matched_rule.id)
                    modified = modified_rule_fields(matched_rule)
                    matched_rule.source_quote = str(generated["source_quote"])
                    matched_rule.source_location = location_str
                    matched_rule.source_start = int(generated["source_start"])
                    matched_rule.source_end = int(generated["source_end"])
                    matched_rule.deduplication_key = deduplication_key
                    for field_name, new_val in (
                        ("subject", generated["subject"]),
                        ("constraint_text", generated["constraint_text"]),
                        ("constraint_json", constraint_json_text),
                        ("condition", generated["condition"]),
                        ("severity", generated["severity"]),
                    ):
                        if field_name not in modified:
                            setattr(matched_rule, field_name, new_val)
                    matched_rule.applicability_auto = with_modified_fields(
                        str(generated["_applicability"]), modified
                    )
                    if matched_rule.applicability_source != SOURCE_MANUAL:
                        apply_rule_applicability(
                            matched_rule,
                            generated_rule_applicability(
                                session,
                                legal_act,
                                str(generated["_applicability"]),
                                min_confidence=min_confidence,
                            ),
                        )
                else:
                    rule_code = (
                        f"{source_code}-{chunk_id.rsplit(':', 1)[-1]}-{index:03d}-"
                        f"{deduplication_key[:8]}"
                    )[:100]
                    while (
                        session.scalar(select(AuditRule.id).where(AuditRule.rule_code == rule_code))
                        is not None
                    ):
                        rule_code = f"{source_code}-{deduplication_key[:12]}-{index:03d}"[:100]
                    target_rule = AuditRule(
                        legal_act_id=legal_act_id,
                        is_generated=True,
                        deduplication_key=deduplication_key,
                        source_quote=generated["source_quote"],
                        source_location=location_str,
                        source_start=generated["source_start"],
                        source_end=generated["source_end"],
                        rule_code=rule_code,
                        subject=generated["subject"],
                        constraint_text=generated["constraint_text"],
                        constraint_json=constraint_json_text,
                        condition=generated["condition"],
                        severity=generated["severity"],
                    )
                    target_rule.applicability_auto = generated["_applicability"]
                    apply_rule_applicability(
                        target_rule,
                        generated_rule_applicability(
                            session,
                            legal_act,
                            generated["_applicability"],
                            min_confidence=min_confidence,
                        ),
                    )
                    session.add(target_rule)
                    session.flush()
                    matched_existing_ids.add(target_rule.id)
                    existing_generated.append(target_rule)

                if generated["_suggestion"] is not None:
                    record_type_suggestion(
                        session, generated["_suggestion"], legal_act_id=legal_act_id
                    )

            total_rejected_in_chunk = rejected_rules + duplicates
            messages = [*rejection_messages, *skipped_messages]
            if duplicates:
                messages.append("duplicate generated rules were not published")
            chunk_status = (
                "failed"
                if total_rejected_in_chunk and not accepted_in_chunk
                else "partial"
                if total_rejected_in_chunk
                else "accepted"
            )
            session.add(
                RuleExtractionResult(
                    legal_act_id=legal_act_id,
                    chunk_id=chunk_id,
                    status=chunk_status,
                    error_code=first_rejection_code if rejected_rules else None,
                    rules_total=len(chunk_rules) + rejected_rules,
                    rules_accepted=accepted_in_chunk,
                    rules_rejected=total_rejected_in_chunk,
                    diagnostic_message="; ".join(messages)[:1000] or None,
                    processing_version=processing_version,
                )
            )
            session.flush()
            self._sync_legal_act_counters(session, legal_act)
        return duplicates

    def _finalize_legal_act(
        self,
        *,
        legal_act_id: int,
        total_chunks: int,
        partial_reprocess: bool,
        provider_failures: int,
        model_failure: Exception | None,
        matched_existing_ids: set[int],
        cancelled: bool,
    ) -> dict[str, Any]:
        with self._session_factory.begin() as session:
            legal_act = session.get(LegalAct, legal_act_id)
            assert legal_act is not None
            if not partial_reprocess and provider_failures == 0 and model_failure is None and not cancelled:
                existing_generated = list(
                    session.scalars(
                        select(AuditRule).where(
                            AuditRule.legal_act_id == legal_act_id,
                            AuditRule.is_generated.is_(True),
                        )
                    ).all()
                )
                obsolete_ids = [
                    rule.id
                    for rule in existing_generated
                    if rule.id not in matched_existing_ids
                    and not modified_rule_fields(rule)
                    and rule.applicability_source != SOURCE_MANUAL
                ]
                if obsolete_ids:
                    session.execute(
                        update(AuditFinding)
                        .where(AuditFinding.rule_id.in_(obsolete_ids))
                        .values(rule_id=None)
                    )
                    session.execute(
                        delete(AuditRule).where(AuditRule.id.in_(obsolete_ids))
                    )
            session.flush()

            all_diagnostics = list(
                session.scalars(
                    select(RuleExtractionResult).where(
                        RuleExtractionResult.legal_act_id == legal_act_id
                    )
                ).all()
            )
            accepted_diag_chunks = sum(
                1 for item in all_diagnostics if item.status in {"accepted", "partial"}
            )
            failed_diag_chunks = sum(1 for item in all_diagnostics if item.status == "failed")
            partial_diag_chunks = sum(1 for item in all_diagnostics if item.status == "partial")
            total_rejected = sum(item.rules_rejected for item in all_diagnostics)
            total_published = (
                session.scalar(
                    select(func.count())
                    .select_from(AuditRule)
                    .where(
                        AuditRule.legal_act_id == legal_act_id,
                        AuditRule.is_generated.is_(True),
                    )
                )
                or 0
            )

            legal_act.chunks_total = total_chunks
            legal_act.chunks_processed = accepted_diag_chunks
            legal_act.rules_accepted = total_published
            legal_act.rules_rejected = total_rejected

            if cancelled:
                legal_act.processing_status = "partial" if accepted_diag_chunks > 0 else "uploaded"
            elif model_failure is not None and total_published == 0 and accepted_diag_chunks == 0:
                legal_act.processing_status = "failed"
            elif failed_diag_chunks > 0 and total_published == 0 and (
                provider_failures > 0 or accepted_diag_chunks == 0
            ):
                legal_act.processing_status = "failed"
            elif (
                failed_diag_chunks > 0
                or partial_diag_chunks > 0
                or len(all_diagnostics) < total_chunks
            ):
                legal_act.processing_status = "partial"
            else:
                legal_act.processing_status = "completed"

            return {
                "legal_act_id": legal_act.id,
                "processing_status": legal_act.processing_status,
                "chunks_total": legal_act.chunks_total,
                "chunks_processed": legal_act.chunks_processed,
                "rules_accepted": legal_act.rules_accepted,
                "rules_rejected": legal_act.rules_rejected,
            }

    @staticmethod
    def _sync_legal_act_counters(session: Session, legal_act: LegalAct) -> None:
        all_diagnostics = list(
            session.scalars(
                select(RuleExtractionResult).where(
                    RuleExtractionResult.legal_act_id == legal_act.id
                )
            ).all()
        )
        legal_act.chunks_processed = sum(
            1 for item in all_diagnostics if item.status in {"accepted", "partial"}
        )
        legal_act.rules_rejected = sum(item.rules_rejected for item in all_diagnostics)
        legal_act.rules_accepted = (
            session.scalar(
                select(func.count())
                .select_from(AuditRule)
                .where(
                    AuditRule.legal_act_id == legal_act.id,
                    AuditRule.is_generated.is_(True),
                )
            )
            or 0
        )
