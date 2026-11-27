"""Tests for provider retry/Retry-After handling, incremental legal-act checkpointing, and audit progress."""

from __future__ import annotations

import io
import json
from urllib import error as urllib_error

import pytest
from sqlalchemy import select

from edm_auditor.audit_engine import AuditEngine, ChunkedStatementExtractor, LLMInterpreter
from edm_auditor.audit_engine.matching import RuleMatcher
from edm_auditor.audit_engine.persistence import AuditPersistence
from edm_auditor.database import Base, create_engine_for, create_session_factory
from edm_auditor.database.enums import DocumentStatus
from edm_auditor.database.models import AuditRule, Document, DocumentType, LegalAct
from edm_auditor.jobs import (
    JobCancelledError,
    JobContext,
    ProviderRateLimiter,
    bind_job_context,
    bind_rate_limiter,
)
from edm_auditor.jobs.legal_act_processor import LegalActProcessor
from edm_auditor.model_config import (
    AuditMatchingConfig,
    LegalActChunkingConfig,
    LegalActProcessingConfig,
    ModelConfig,
    ModelSettings,
)
from edm_auditor.model_providers import _parse_retry_after, _post_json


class _RecordingSink:
    def __init__(self, *, cancel_on_call: int | None = None) -> None:
        self.updates: list[tuple[int | None, int | None, str | None, str | None]] = []
        self._cancel_on_call = cancel_on_call
        self._cancel_checks = 0
        self.cancel_flag = False

    def update_progress(self, job_id, *, current=None, total=None, stage=None, message=None):
        self.updates.append((current, total, stage, message))

    def is_cancel_requested(self, job_id) -> bool:
        self._cancel_checks += 1
        if self._cancel_on_call is not None and self._cancel_checks >= self._cancel_on_call:
            return True
        return self.cancel_flag


def test_parse_retry_after_seconds_and_suffix():
    assert _parse_retry_after("15") == 15.0
    assert _parse_retry_after("4.5s") == 4.5
    assert _parse_retry_after("invalid") is None


def test_post_json_respects_retry_after_penalizes_limiter_and_reports_wait(monkeypatch):
    calls = 0

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(_req, timeout=30):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib_error.HTTPError(
                url="http://example.test/v1/chat/completions",
                code=429,
                msg="Too Many Requests",
                hdrs={"Retry-After": "3"},
                fp=io.BytesIO(b"rate limited"),
            )
        return _FakeResp()

    monkeypatch.setattr("edm_auditor.model_providers.request.urlopen", fake_urlopen)

    slept: list[float] = []
    sink = _RecordingSink()
    ctx = JobContext(1, sink, sleep_fn=lambda s: slept.append(s))
    limiter = ProviderRateLimiter(sleep_fn=lambda s: slept.append(s))

    cfg = ModelConfig(
        provider="openai-compatible",
        model="demo-model",
        base_url="http://example.test/v1",
        retry_attempts=2,
        retry_backoff_factor=1.0,
        retry_max_wait_seconds=10.0,
        requests_per_minute=0.0,
    )
    with bind_rate_limiter(limiter), bind_job_context(ctx):
        result = _post_json(cfg, "chat/completions", {"messages": []}, timeout=5.0)

    assert result == {"ok": True}
    assert calls == 2
    assert sum(slept) == pytest.approx(3.0, abs=1e-6)
    assert any(stage == "rate_limit_wait" for _, _, stage, _ in sink.updates)


def test_legal_act_processor_incremental_checkpoint_cancel_and_resume(tmp_path):
    engine = create_engine_for(f"sqlite:///{tmp_path / 'act.sqlite3'}")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    try:
        with session_factory.begin() as session:
            session.add(DocumentType(code="contract", name="Contract", description=""))
            act = LegalAct(
                code="TK",
                title="Labour Code",
                article_text=(
                    "Статья 1.\n"
                    "Работодатель обязан уведомить работника не менее чем за 15 дней до изменения условий.\n\n"
                    "Статья 2.\n"
                    "Продолжительность основного отпуска не может быть менее 24 календарных дней.\n"
                ),
            )
            session.add(act)
            session.flush()
            act_id = act.id

        extracted_chunks: list[str] = []
        sink = _RecordingSink()
        ctx = JobContext(10, sink)

        class _FakeExtractor:
            model_name = "fake"
            last_skipped_norms = ()

            def extract_rules(self, text, **kwargs):
                extracted_chunks.append(kwargs["source_location"])
                if len(extracted_chunks) == 1:
                    # Request cancellation after chunk 1 completes.
                    sink.cancel_flag = True
                    return [
                        {
                            "subject": "срок уведомления",
                            "constraint_text": "не менее 15 дней",
                            "constraint_json": {
                                "kind": "value",
                                "operator": "gte",
                                "value": 15,
                                "unit": "day",
                            },
                            "condition": "",
                            "severity": "high",
                            "source_quote": "уведомить работника не менее чем за 15 дней",
                            "applicability_scope": "typed",
                            "document_types": ["contract"],
                            "applicability_confidence": 0.95,
                            "suggested_type_name": "",
                            "suggested_type_reason": "",
                        }
                    ]
                return [
                    {
                        "subject": "продолжительность основного отпуска",
                        "constraint_text": "не менее 24 календарных дней",
                        "constraint_json": {
                            "kind": "value",
                            "operator": "gte",
                            "value": 24,
                            "unit": "day",
                        },
                        "condition": "",
                        "severity": "high",
                        "source_quote": "не может быть менее 24 календарных дней",
                        "applicability_scope": "typed",
                        "document_types": ["contract"],
                        "applicability_confidence": 0.95,
                        "suggested_type_name": "",
                        "suggested_type_reason": "",
                    }
                ]

        settings = ModelSettings(
            embedding=ModelConfig(provider="openai-compatible", model="emb", base_url="http://x", dimension=3),
            llm=ModelConfig(provider="openai-compatible", model="llm", base_url="http://x", structured_output="json_schema"),
            extractor=ModelConfig(provider="openai-compatible", model="ext", base_url="http://x"),
            processing=LegalActProcessingConfig(
                chunking=LegalActChunkingConfig(max_chars=120, overlap_chars=0),
            ),
        )
        processor = LegalActProcessor(session_factory, _FakeExtractor(), settings)

        # First run cancels after chunk 1 — chunk 1's rule must already be saved!
        with pytest.raises(JobCancelledError) as exc_info:
            processor.process(act_id, job_context=ctx)
        assert exc_info.value.result is not None
        assert exc_info.value.result["processing_status"] == "partial"
        assert exc_info.value.result["chunks_processed"] == 1
        assert exc_info.value.result["rules_accepted"] == 1

        with session_factory() as session:
            act_mid = session.get(LegalAct, act_id)
            assert act_mid is not None
            assert act_mid.processing_status == "partial"
            assert act_mid.chunks_processed == 1
            assert len(session.scalars(select(AuditRule)).all()) == 1

        # Second run with only_failed=True resumes the remaining unprocessed chunk!
        sink.cancel_flag = False
        sink.updates.clear()
        summary = processor.process(act_id, only_failed=True, job_context=ctx)
        assert summary["processing_status"] == "completed"
        assert summary["chunks_processed"] == 2
        assert summary["rules_accepted"] == 2
        assert len(extracted_chunks) == 2
    finally:
        engine.dispose()


def test_audit_persistence_reports_progress_and_restores_status_on_cancel(tmp_path):
    engine = create_engine_for(f"sqlite:///{tmp_path / 'audit.sqlite3'}")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    try:
        with session_factory.begin() as session:
            dt = DocumentType(code="contract", name="Contract", description="")
            session.add(dt)
            doc = Document(
                title="Employment Contract",
                file_type="txt",
                file_path="contract.txt",
                raw_text="Отпуск составляет 20 календарных дней.",
                status=DocumentStatus.UPLOADED.value,
                classification_status="classified",
                classification_confidence=0.95,
                confirmed_types=[dt],
            )
            rule = AuditRule(
                rule_code="R1",
                subject="отпуск",
                constraint_text="не менее 24 дней",
                constraint_json=json.dumps({"kind": "value", "operator": "gte", "value": 24, "unit": "day"}),
                severity="high",
                applicability_scope="universal",
                is_active=True,
            )
            session.add_all([doc, rule])
            session.flush()
            doc_id = doc.id

        sink = _RecordingSink()
        ctx = JobContext(22, sink)

        class _FakeStmtProvider:
            model_name = "fake"

            def extract_statements(self, text, *, source_language="auto"):
                return [
                    {
                        "subject": "отпуск",
                        "statement_text": "Отпуск составляет 20 дней",
                        "constraint_json": {"kind": "value", "operator": "eq", "value": 20, "unit": "day"},
                        "source_quote": "Отпуск составляет 20 календарных дней.",
                    }
                ]

        class _CancellingEmbedder:
            model_name = "emb"
            dimension = 3

            def embed_documents(self, texts):
                sink.cancel_flag = True
                return [(1.0, 0.0, 0.0) for _ in texts]

            def embed_query(self, text):
                return (1.0, 0.0, 0.0)

        class _FakeLLM:
            model_name = "llm"

            def generate(self, **kwargs):
                return json.dumps(
                    {
                        "schema_version": "4",
                        "analyses": [
                            {
                                "finding_key": "R1",
                                "matched_statement_id": 1,
                                "condition_applicable": True,
                                "is_mandatory_condition": True,
                                "is_violation": True,
                                "explanation": "Меньше 24 дней",
                                "recommendation": "Увеличить до 24 дней",
                                "confidence": 0.99,
                            }
                        ],
                        "general_summary": "Найдено 1 нарушение",
                    }
                )

        persistence = AuditPersistence(
            session_factory,
            engine=AuditEngine(
                statement_extractor=ChunkedStatementExtractor(_FakeStmtProvider())
            ),
            neural_interpreter=LLMInterpreter(_FakeLLM()),
            rule_matcher=RuleMatcher(
                _FakeLLM(),
                _CancellingEmbedder(),
                AuditMatchingConfig(rules_per_request=5),
            ),
        )

        # Cancel happens right after embedding -> document status restored to uploaded (not error/processing).
        with pytest.raises(JobCancelledError):
            persistence.audit_document(doc_id, job_context=ctx)

        with session_factory() as session:
            reloaded = session.get(Document, doc_id)
            assert reloaded is not None
            assert reloaded.status == DocumentStatus.UPLOADED.value

        # Now run without cancellation -> completes and emits ordered progress stages.
        class _NormalEmbedder(_CancellingEmbedder):
            def embed_documents(self, texts):
                return [(1.0, 0.0, 0.0) for _ in texts]

        sink.cancel_flag = False
        sink.updates.clear()
        persistence_ok = AuditPersistence(
            session_factory,
            engine=AuditEngine(
                statement_extractor=ChunkedStatementExtractor(_FakeStmtProvider())
            ),
            neural_interpreter=LLMInterpreter(_FakeLLM()),
            rule_matcher=RuleMatcher(
                _FakeLLM(),
                _NormalEmbedder(),
                AuditMatchingConfig(rules_per_request=5),
            ),
        )
        report = persistence_ok.audit_document(doc_id, job_context=ctx)
        assert report.total_findings == 1
        stages = [stage for _, _, stage, _ in sink.updates]
        assert "embedding_candidates" in stages
        assert "matching_rules" in stages
        assert "saving_report" in stages
    finally:
        engine.dispose()
