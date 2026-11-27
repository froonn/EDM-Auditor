"""Integration tests against a live PostgreSQL + pgvector instance.

Activate by setting EDM_TEST_DATABASE_URL (e.g.
``postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor_test``).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from edm_auditor.api import create_app
from edm_auditor.api.config import ApiSettings
from edm_auditor.auth.errors import InvalidCredentialsError, LoginRateLimitedError
from edm_auditor.auth.rate_limit import DbLoginRateLimiter
from edm_auditor.auth.service import authenticate_user, create_super_admin
from edm_auditor.database.connection import create_engine_for, create_session_factory
from edm_auditor.database.migrate_sqlite_to_pg import migrate_sqlite_to_postgres
from edm_auditor.database.models import (
    AuditReport,
    AuditResolution,
    AuditRule,
    Base,
    Document,
    DocumentType,
    LegalAct,
    User,
    legal_act_document_types,
    rule_document_types,
)
from edm_auditor.rag.models import TextChunk
from edm_auditor.rag.pg_vector_store import HNSW_INDEX_NAME, PgVectorStore
from edm_auditor.rag.vector_store import SQLiteVectorStore

MIGRATIONS = Path(__file__).parents[2] / "migrations"
PG_URL = os.environ.get("EDM_TEST_DATABASE_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not PG_URL,
    reason="Set EDM_TEST_DATABASE_URL to run PostgreSQL + pgvector integration tests",
)


def _alembic_cfg(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _reset_public_schema(url: str) -> None:
    engine = create_engine_for(url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA IF EXISTS public CASCADE")
            conn.exec_driver_sql("CREATE SCHEMA public")
            conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
    finally:
        engine.dispose()


@pytest.fixture
def clean_pg_url() -> Iterator[str]:
    _reset_public_schema(PG_URL)
    yield PG_URL
    _reset_public_schema(PG_URL)


def test_alembic_full_chain_and_jsonb_timestamptz_on_postgresql(clean_pg_url: str) -> None:
    cfg = _alembic_cfg(clean_pg_url)
    command.upgrade(cfg, "head")

    engine = create_engine_for(clean_pg_url)
    try:
        insp = inspect(engine)
        for table in Base.metadata.sorted_tables:
            assert insp.has_table(table.name), f"missing table {table.name}"
            cols = {c["name"] for c in insp.get_columns(table.name)}
            assert cols == {c.name for c in table.columns}

        # Verify JSONB and TIMESTAMPTZ native PostgreSQL types.
        with engine.connect() as conn:
            rule_json_type = conn.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_name = 'audit_rules' AND column_name = 'constraint_json'"
                )
            ).scalar_one()
            assert rule_json_type == "jsonb"

            session_exp_type = conn.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_name = 'user_sessions' AND column_name = 'expires_at'"
                )
            ).scalar_one()
            assert session_exp_type == "timestamp with time zone"

        # Single super-admin partial unique index works on PostgreSQL.
        sf = create_session_factory(engine)
        with sf.begin() as session:
            create_super_admin(
                session,
                username="root",
                email="root@example.com",
                password="super-secret-password",
            )
        with pytest.raises(IntegrityError):
            with sf.begin() as session:
                session.add(
                    User(
                        username="root2",
                        email="root2@example.com",
                        hashed_password="hash",
                        is_super_admin=True,
                    )
                )

        # Downgrade 0015 -> 0013 and re-upgrade -> head cleanly.
        command.downgrade(cfg, "0013_auth_groups_rbac")
        assert not inspect(engine).has_table("background_jobs")
        assert not inspect(engine).has_table("rag_vectors")
        command.upgrade(cfg, "head")
        assert inspect(engine).has_table("rag_vectors")
        assert inspect(engine).has_table("background_jobs")
        assert inspect(engine).has_table("provider_rate_limits")
    finally:
        engine.dispose()


def test_background_jobs_skip_locked_and_pg_rate_limiter(clean_pg_url: str) -> None:
    from edm_auditor.database.enums import JobTargetType, JobType
    from edm_auditor.jobs import DuplicateActiveJobError, JobRepository, ProviderRateLimiter

    command.upgrade(_alembic_cfg(clean_pg_url), "head")
    engine = create_engine_for(clean_pg_url)
    sf = create_session_factory(engine)
    try:
        repo = JobRepository(sf)
        j1 = repo.enqueue(
            job_type=JobType.LEGAL_ACT_EXTRACT,
            target_type=JobTargetType.LEGAL_ACT,
            target_id=1,
            target_title="Act 1",
        )
        j2 = repo.enqueue(
            job_type=JobType.LEGAL_ACT_EXTRACT,
            target_type=JobTargetType.LEGAL_ACT,
            target_id=2,
            target_title="Act 2",
        )
        # Duplicate active job for same target is rejected by partial unique index.
        with pytest.raises(DuplicateActiveJobError) as exc_info:
            repo.enqueue(
                job_type=JobType.LEGAL_ACT_EXTRACT,
                target_type=JobTargetType.LEGAL_ACT,
                target_id=1,
                target_title="Act 1",
            )
        assert exc_info.value.existing_job_id == j1.id

        # Two workers claim distinct jobs via FOR UPDATE SKIP LOCKED.
        claimed_a = repo.claim_next("pg-worker-a")
        claimed_b = repo.claim_next("pg-worker-b")
        assert claimed_a is not None and claimed_b is not None
        assert {claimed_a.id, claimed_b.id} == {j1.id, j2.id}
        assert repo.claim_next("pg-worker-c") is None

        # PostgreSQL-backed ProviderRateLimiter persists slots across instances.
        slept: list[float] = []
        limiter_a = ProviderRateLimiter(sf, sleep_fn=slept.append)
        limiter_b = ProviderRateLimiter(sf, sleep_fn=slept.append)
        assert limiter_a.acquire("google-ai-studio:gemini", 60.0) == 0.0
        waited = limiter_b.acquire("google-ai-studio:gemini", 60.0)
        assert waited > 0.0
        assert sum(slept) > 0.0
    finally:
        engine.dispose()


def test_pgvector_store_768_and_3072_hnsw_and_sql_filtering(clean_pg_url: str) -> None:
    command.upgrade(_alembic_cfg(clean_pg_url), "head")
    engine = create_engine_for(clean_pg_url)
    sf = create_session_factory(engine)

    try:
        with sf.begin() as session:
            session.add_all(
                [
                    DocumentType(code="contract", name="Contract"),
                    DocumentType(code="order", name="Order"),
                ]
            )
            act1 = LegalAct(code="ACT-1", title="Labour Code", article_text="Vacation")
            act2 = LegalAct(code="ACT-2", title="Orders Act", article_text="Orders")
            session.add_all([act1, act2])
            session.flush()
            rule_active = AuditRule(
                rule_code="R-ACTIVE",
                subject="Vacation",
                constraint_text=">= 24 days",
                applicability_scope="typed",
                severity="high",
                is_active=True,
                legal_act_id=act1.id,
            )
            rule_inactive = AuditRule(
                rule_code="R-INACTIVE",
                subject="Old rule",
                constraint_text="Disabled",
                applicability_scope="typed",
                severity="low",
                is_active=False,
                legal_act_id=act1.id,
            )
            rule_order = AuditRule(
                rule_code="R-ORDER",
                subject="Order rule",
                constraint_text="Must have number",
                applicability_scope="typed",
                severity="medium",
                is_active=True,
                legal_act_id=act2.id,
            )
            session.add_all([rule_active, rule_inactive, rule_order])
            session.flush()
            session.execute(
                rule_document_types.insert(),
                [
                    {"rule_id": rule_active.id, "document_type_code": "contract"},
                    {"rule_id": rule_inactive.id, "document_type_code": "contract"},
                    {"rule_id": rule_order.id, "document_type_code": "order"},
                ],
            )
            session.execute(
                legal_act_document_types.insert(),
                [{"legal_act_id": act1.id, "document_type_code": "contract"}],
            )
            act1_id, act2_id = act1.id, act2.id
            r_active_id, r_inactive_id, r_order_id = rule_active.id, rule_inactive.id, rule_order.id

        # 1) 768-dim store uses vector_cosine_ops HNSW index.
        store_768 = PgVectorStore(
            engine,
            embedding_model="local-multilingual",
            dimension=768,
            chunking_version="structure-v1",
            check_metadata=False,
        )
        v_a = (1.0,) + (0.0,) * 767
        v_b = (0.9, 0.1) + (0.0,) * 766
        v_c = (0.8, 0.2) + (0.0,) * 766
        store_768.replace(
            [
                (TextChunk("c1", act1_id, r_active_id, "Active vacation", 0, 0, 15, "structure-v1", "h1"), v_a),
                (TextChunk("c2", act1_id, r_inactive_id, "Inactive rule", 0, 0, 13, "structure-v1", "h2"), v_b),
                (TextChunk("c3", act2_id, r_order_id, "Order text", 0, 0, 10, "structure-v1", "h3"), v_c),
            ]
        )
        assert store_768.count() == 3

        with engine.connect() as conn:
            idx_def = conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"),
                {"n": HNSW_INDEX_NAME},
            ).scalar_one()
            assert "vector_cosine_ops" in idx_def
            assert "(768)" in idx_def

        active_results = store_768.search(v_a, k=5, active_rules_only=True)
        assert [r.chunk.chunk_id for r in active_results] == ["c1", "c3"]

        order_results = store_768.search(v_a, k=5, document_types=["order"], active_rules_only=True)
        assert [r.chunk.chunk_id for r in order_results] == ["c3"]

        # 2) Switching to 3072-dim (Gemini gemini-embedding-2) uses halfvec_cosine_ops HNSW index!
        store_3072 = PgVectorStore(
            engine,
            embedding_model="gemini-embedding-2",
            dimension=3072,
            chunking_version="structure-v1",
            check_metadata=False,
        )
        v3072_a = (1.0,) + (0.0,) * 3071
        v3072_b = (0.0, 1.0) + (0.0,) * 3070
        store_3072.replace(
            [
                (TextChunk("g1", act1_id, r_active_id, "Gemini chunk 1", 0, 0, 14, "structure-v1", "gh1"), v3072_a),
                (TextChunk("g2", act2_id, r_order_id, "Gemini chunk 2", 0, 0, 14, "structure-v1", "gh2"), v3072_b),
            ]
        )
        with engine.connect() as conn:
            idx_def_3072 = conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"),
                {"n": HNSW_INDEX_NAME},
            ).scalar_one()
            assert "halfvec_cosine_ops" in idx_def_3072
            assert "(3072)" in idx_def_3072

        g_results = store_3072.search(v3072_a, k=2, threshold=0.5)
        assert len(g_results) == 1
        assert g_results[0].chunk.chunk_id == "g1"
        assert g_results[0].score > 0.99
    finally:
        engine.dispose()


def test_api_end_to_end_and_sqlite_migration_on_postgresql(
    clean_pg_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes import patch_fake_providers

    patch_fake_providers(monkeypatch)
    command.upgrade(_alembic_cfg(clean_pg_url), "head")

    settings = ApiSettings(
        database_url=clean_pg_url,
        upload_dir=tmp_path / "uploads",
        rag_index_path=tmp_path / "should_not_be_created.sqlite3",
        log_file=tmp_path / "debug.log",
        initial_admin_username="root",
        initial_admin_email="root@example.com",
        initial_admin_password="super-secret-password",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "root", "password": "super-secret-password"},
        )
        assert login.status_code == 200
        assert login.json()["is_super_admin"] is True

        # Create legal act and verify RAG index is stored in PostgreSQL, not SQLite file.
        act = client.post(
            "/api/legal-acts",
            json={"code": "TK-PG", "title": "PG Act", "article_text": "Отпуск не менее 24 дней."},
        )
        assert act.status_code == 201
        assert not settings.rag_index_path.exists()

        # Verify shared DB rate limiter blocks across independent limiter instances on PG.
        sf = app.state.session_factory
        limiter_a = DbLoginRateLimiter(sf, max_attempts=2, window_seconds=300)
        limiter_b = DbLoginRateLimiter(sf, max_attempts=2, window_seconds=300)
        for _ in range(2):
            limiter_a.check("192.168.1.99", "root")
            with sf.begin() as s:
                with pytest.raises(InvalidCredentialsError):
                    authenticate_user(s, username="root", password="bad", ip_address="192.168.1.99")
        with pytest.raises(LoginRateLimitedError):
            limiter_b.check("192.168.1.99", "root")

    # Now test migrating a populated SQLite DB + legacy RAG SQLite into PostgreSQL.
    src_sqlite = tmp_path / "legacy.sqlite3"
    rag_sqlite = tmp_path / "rag.sqlite3"
    src_engine = create_engine_for(f"sqlite:///{src_sqlite}")
    Base.metadata.create_all(src_engine)
    src_sf = create_session_factory(src_engine)
    with src_sf.begin() as s:
        u = create_super_admin(
            s, username="migrated", email="migrated@example.com", password="super-secret-password"
        )
        act_obj = LegalAct(code="TK-MIG", title="Migrated Act", article_text="Article text")
        doc_obj = Document(
            user_id=u.id,
            title="Doc",
            file_type="txt",
            file_path="uploads/d.txt",
            raw_text="Body",
            status="audited",
        )
        rep_obj = AuditReport(document=doc_obj, total_findings=0, summary="{}")
        res_obj = AuditResolution(
            report=rep_obj, author_id=u.id, author_name="migrated", decision="approved", comment="OK"
        )
        s.add_all([act_obj, doc_obj, rep_obj, res_obj])
        s.flush()
        act_id = act_obj.id
    src_engine.dispose()

    legacy_rag = SQLiteVectorStore(
        rag_sqlite, embedding_model="test-emb", dimension=3, chunking_version="structure-v1"
    )
    legacy_rag.replace(
        [(TextChunk("m1", act_id, None, "Article text", 0, 0, 12, "structure-v1", "mh1"), (1.0, 0.0, 0.0))]
    )

    report = migrate_sqlite_to_postgres(
        f"sqlite:///{src_sqlite}",
        clean_pg_url,
        truncate_target=True,
        rag_source_path=rag_sqlite,
    )
    assert report.table_counts["users"] == 1
    assert report.table_counts["legal_acts"] == 1
    assert report.rag_vectors_copied == 1

    # Verify PostgreSQL sequences were advanced so new inserts succeed without PK collision.
    pg_engine = create_engine_for(clean_pg_url)
    pg_sf = create_session_factory(pg_engine)
    try:
        with pg_sf.begin() as s:
            new_act = LegalAct(code="TK-NEW", title="After migration", article_text="New")
            s.add(new_act)
            s.flush()
            assert new_act.id > act_id
    finally:
        pg_engine.dispose()
