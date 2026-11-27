"""Audit orchestration independent of the database implementation."""

from collections.abc import Callable, Iterable

from edm_auditor.jobs.context import JobCancelledError
from edm_auditor.rag.exceptions import RAGError

from .exceptions import InvalidRuleConfiguration
from .extractors import ChunkedStatementExtractor, extract_entities, statements_from_provider
from .models import (
    AuditResult,
    FindingDraft,
    RuleDiagnostic,
    RuleSpec,
    StatementSpec,
)
from .neural_errors import AuditModelError
from .validators import validate_rule
from .rag_validator import ContextSearcher


class AuditEngine:
    """Run active rules and produce stable, source-preserving findings."""

    def __init__(
        self,
        rag_searcher: ContextSearcher | None = None,
        *,
        statement_extractor: Callable[[str], tuple[StatementSpec, ...]] | None = None,
    ) -> None:
        self._rag_searcher = rag_searcher
        self._statement_extractor = statement_extractor

    @property
    def statement_extractor(self) -> Callable[[str], tuple[StatementSpec, ...]] | None:
        return self._statement_extractor

    def estimate_statement_chunks(self, text: str) -> int:
        if isinstance(self._statement_extractor, ChunkedStatementExtractor):
            return self._statement_extractor.chunk_count(text)
        return 1 if self._statement_extractor is not None else 0

    def extract_statements(
        self,
        text: str,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[StatementSpec, ...]:
        """Extract document statements using the configured statement extractor."""
        if self._statement_extractor is None:
            return ()
        try:
            if isinstance(self._statement_extractor, ChunkedStatementExtractor):
                raw = self._statement_extractor(
                    text,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                )
            else:
                if cancel_check is not None and cancel_check():
                    raise JobCancelledError()
                raw = self._statement_extractor(text)
                if on_progress is not None:
                    on_progress(1, 1)
            if not raw:
                return ()
            first = raw[0]
            if isinstance(first, StatementSpec):
                return tuple(raw)
            if isinstance(first, dict) and "statement_text" in first:
                return statements_from_provider(text, raw)
            return ()
        except JobCancelledError:
            raise
        except (RuntimeError, ValueError, TypeError) as exc:
            raise AuditModelError("entity extraction model failed") from exc

    def audit(
        self,
        text: str,
        rules: Iterable[RuleSpec],
        *,
        statements: Iterable[StatementSpec] | None = None,
    ) -> AuditResult:
        findings: list[FindingDraft] = []
        diagnostics: list[RuleDiagnostic] = []
        entities = extract_entities(text)
        resolved_statements: tuple[StatementSpec, ...] = (
            tuple(statements) if statements is not None else ()
        )
        if statements is None:
            resolved_statements = self.extract_statements(text)
        for rule in rules:
            if not rule.is_active:
                continue
            try:
                findings.extend(validate_rule(rule, text, entities, resolved_statements))
            except (ValueError, TypeError) as exc:
                diagnostics.append(RuleDiagnostic(rule.rule_code, str(exc)))
        unique = {finding.deduplication_key: finding for finding in findings}
        ordered = tuple(
            sorted(
                unique.values(),
                key=lambda finding: (
                    finding.start_char if finding.start_char is not None else len(text),
                    finding.severity,
                    finding.rule_code,
                ),
            )
        )
        return AuditResult(ordered, tuple(sorted(diagnostics, key=lambda item: item.rule_code)))
