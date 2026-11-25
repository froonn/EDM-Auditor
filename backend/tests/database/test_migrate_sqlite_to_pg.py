from pathlib import Path

import pytest

from edm_auditor.auth.service import create_super_admin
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
)


def test_migrate_sqlite_to_target_copies_all_rows_and_respects_truncate(tmp_path: Path) -> None:
    src_path = tmp_path / "src.sqlite3"
    dst_path = tmp_path / "dst.sqlite3"
    src_url = f"sqlite:///{src_path}"
    dst_url = f"sqlite:///{dst_path}"

    src_engine = create_engine_for(src_url)
    Base.metadata.create_all(src_engine)
    src_factory = create_session_factory(src_engine)

    with src_factory.begin() as session:
        user = create_super_admin(
            session,
            username="admin",
            email="admin@example.com",
            password="super-secret-password",
        )
        doc_type = DocumentType(code="contract", name="Contract", description="Labour contract")
        act = LegalAct(code="TK-RB", title="Labour Code", article_text="Article 1")
        rule = AuditRule(
            rule_code="R-1",
            subject="Vacation",
            constraint_text="At least 24 days",
            constraint_json='{"kind": "value", "operator": "gte", "value": 24, "unit": "day"}',
            severity="high",
            legal_act=act,
        )
        doc = Document(
            user_id=user.id,
            title="Employment contract",
            file_type="txt",
            file_path="uploads/c.txt",
            raw_text="Vacation is 24 days",
            status="audited",
        )
        report = AuditReport(document=doc, total_findings=0, summary="{}")
        resolution = AuditResolution(
            report=report,
            author_id=user.id,
            author_name="admin",
            decision="approved",
            comment="OK",
        )
        session.add_all([doc_type, act, rule, doc, report, resolution])
    src_engine.dispose()

    dst_engine = create_engine_for(dst_url)
    Base.metadata.create_all(dst_engine)
    dst_engine.dispose()

    report = migrate_sqlite_to_postgres(src_url, dst_url)
    assert report.table_counts["users"] == 1
    assert report.table_counts["legal_acts"] == 1
    assert report.table_counts["audit_rules"] == 1
    assert report.table_counts["documents"] == 1
    assert report.table_counts["audit_resolutions"] == 1

    # Running again without --truncate refuses to overwrite non-empty target.
    with pytest.raises(RuntimeError, match="not empty"):
        migrate_sqlite_to_postgres(src_url, dst_url)

    # Running with truncate_target=True succeeds cleanly.
    report2 = migrate_sqlite_to_postgres(src_url, dst_url, truncate_target=True)
    assert report2.table_counts["users"] == 1

    check_engine = create_engine_for(dst_url)
    check_factory = create_session_factory(check_engine)
    with check_factory() as session:
        migrated_user = session.query(User).one()
        assert migrated_user.username == "admin"
        assert migrated_user.is_super_admin is True
        migrated_rule = session.query(AuditRule).one()
        assert migrated_rule.rule_code == "R-1"
    check_engine.dispose()
