"""Add pgvector extension, RAG vector tables, and auth audit composite index."""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from edm_auditor.database.models import VectorColumn

revision: str = "0014_postgresql_pgvector"
down_revision: str | Sequence[str] | None = "0013_auth_groups_rbac"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")

    if not inspector.has_table("rag_index_metadata"):
        op.create_table(
            "rag_index_metadata",
            sa.Column("key", sa.String(100), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False),
        )

    if not inspector.has_table("rag_vectors"):
        op.create_table(
            "rag_vectors",
            sa.Column("chunk_id", sa.String(255), primary_key=True),
            sa.Column(
                "legal_act_id",
                sa.Integer(),
                sa.ForeignKey("legal_acts.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "rule_id",
                sa.Integer(),
                sa.ForeignKey("audit_rules.id", ondelete="CASCADE"),
                nullable=True,
                index=True,
            ),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("chunk_index", sa.Integer(), nullable=False),
            sa.Column("start_char", sa.Integer(), nullable=False),
            sa.Column("end_char", sa.Integer(), nullable=False),
            sa.Column("chunking_version", sa.String(50), nullable=False),
            sa.Column("source_hash", sa.String(64), nullable=False, server_default=""),
            sa.Column("embedding", VectorColumn(), nullable=False),
        )

    if inspector.has_table("auth_audit_log"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("auth_audit_log")}
        if "ix_auth_audit_log_action_created_at" not in existing_indexes:
            op.create_index(
                "ix_auth_audit_log_action_created_at",
                "auth_audit_log",
                ["action", "created_at"],
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("auth_audit_log"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("auth_audit_log")}
        if "ix_auth_audit_log_action_created_at" in existing_indexes:
            op.drop_index("ix_auth_audit_log_action_created_at", table_name="auth_audit_log")

    if inspector.has_table("rag_vectors"):
        op.drop_table("rag_vectors")

    if inspector.has_table("rag_index_metadata"):
        op.drop_table("rag_index_metadata")
