"""Allowed values persisted by the database schema."""

from enum import StrEnum


class GroupKind(StrEnum):
    SYSTEM = "system"
    CUSTOM = "custom"
    PERSONAL = "personal"


class ResolutionDecision(StrEnum):
    APPROVED = "approved"
    NEEDS_REVISION = "needs_revision"
    REJECTED = "rejected"


class DocumentStatus(StrEnum):
    UPLOADED = "uploaded"
    PROCESSING = "processing"
    AUDITED = "audited"
    ERROR = "error"


class AuditSeverity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobType(StrEnum):
    LEGAL_ACT_EXTRACT = "legal_act_extract"
    DOCUMENT_AUDIT = "document_audit"
    DOCUMENT_STATEMENTS_EXTRACT = "document_statements_extract"


class JobTargetType(StrEnum):
    LEGAL_ACT = "legal_act"
    DOCUMENT = "document"
