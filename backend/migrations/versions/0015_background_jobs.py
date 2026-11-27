"""Add background_jobs and provider_rate_limits tables."""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from edm_auditor.database.models import JsonText, UtcDateTime

revision: str = "0015_background_jobs"
down_revision: str | Sequence[str] | None = "0014_postgresql_pgvector"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    is_pg = bind.dialect.name == "postgresql"

    if not inspector.has_table("background_jobs"):
        constraints: list[sa.SchemaItem] = [
            sa.CheckConstraint(
                "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
                name="ck_background_jobs_status",
            ),
            sa.CheckConstraint(
                "job_type IN ('legal_act_extract', 'document_audit', 'document_statements_extract')",
                name="ck_background_jobs_type",
            ),
            sa.CheckConstraint(
                "target_type IN ('legal_act', 'document')",
                name="ck_background_jobs_target_type",
            ),
            sa.CheckConstraint(
                "progress_current >= 0 AND progress_total >= 0",
                name="ck_background_jobs_progress",
            ),
        ]
        if not is_pg:
            constraints.extend(
                [
                    sa.CheckConstraint(
                        "json_valid(payload_json)",
                        name="ck_background_jobs_payload_json",
                    ),
                    sa.CheckConstraint(
                        "result_json IS NULL OR json_valid(result_json)",
                        name="ck_background_jobs_result_json",
                    ),
                ]
            )

        op.create_table(
            "background_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("job_type", sa.String(40), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
            sa.Column("target_type", sa.String(30), nullable=False),
            sa.Column("target_id", sa.Integer(), nullable=False),
            sa.Column("target_title", sa.String(500), nullable=False, server_default=""),
            sa.Column(
                "target_owner_user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "created_by_user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                index=True,
            ),
            sa.Column(
                "payload_json",
                JsonText(),
                nullable=False,
                server_default=sa.text("'{}'::jsonb") if is_pg else "{}",
            ),
            sa.Column("result_json", JsonText(), nullable=True),
            sa.Column("progress_current", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("progress_total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("stage", sa.String(50), nullable=False, server_default="queued"),
            sa.Column("stage_message", sa.String(500), nullable=False, server_default=""),
            sa.Column(
                "cancel_requested",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false") if is_pg else "0",
            ),
            sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("next_retry_at", UtcDateTime(), nullable=True),
            sa.Column("error_code", sa.String(64), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("worker_id", sa.String(100), nullable=True),
            sa.Column("heartbeat_at", UtcDateTime(), nullable=True),
            sa.Column(
                "created_at",
                UtcDateTime(),
                nullable=False,
                server_default=sa.func.current_timestamp(),
            ),
            sa.Column("started_at", UtcDateTime(), nullable=True),
            sa.Column("finished_at", UtcDateTime(), nullable=True),
            sa.Column(
                "updated_at",
                UtcDateTime(),
                nullable=False,
                server_default=sa.func.current_timestamp(),
            ),
            *constraints,
        )
        op.create_index(
            "ix_background_jobs_queue",
            "background_jobs",
            ["status", "next_retry_at", "id"],
        )
        op.create_index(
            "ix_background_jobs_target",
            "background_jobs",
            ["target_type", "target_id", "created_at"],
        )
        op.create_index(
            "ix_background_jobs_user",
            "background_jobs",
            ["created_by_user_id", "created_at"],
        )
        op.create_index(
            "uq_background_jobs_active_target",
            "background_jobs",
            ["job_type", "target_type", "target_id"],
            unique=True,
            sqlite_where=sa.text("status IN ('queued', 'running')"),
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        )

    if not inspector.has_table("provider_rate_limits"):
        op.create_table(
            "provider_rate_limits",
            sa.Column("provider_key", sa.String(150), primary_key=True),
            sa.Column(
                "next_available_at",
                UtcDateTime(),
                nullable=False,
                server_default=sa.func.current_timestamp(),
            ),
            sa.Column(
                "updated_at",
                UtcDateTime(),
                nullable=False,
                server_default=sa.func.current_timestamp(),
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("provider_rate_limits"):
        op.drop_table("provider_rate_limits")

    if inspector.has_table("background_jobs"):
        op.drop_table("background_jobs")
