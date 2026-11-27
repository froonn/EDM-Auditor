"""API tests for /api/jobs, SSE streaming, background enqueueing, cancellation, retry, and RBAC."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from edm_auditor.api.app import create_app
from edm_auditor.api.config import ApiSettings
from edm_auditor.auth.permissions import Permission
from edm_auditor.database.models import AuditRule, Document, DocumentType, LegalAct


def _make_app(tmp_path: Path, monkeypatch, *, execution_mode: str = "worker"):
    config_file = tmp_path / "models.toml"
    config_file.write_text(
        """
[profiles.embedding.fake]
provider = "openai-compatible"
model = "fake-emb"
base_url = "http://127.0.0.1:9999/v1"
dimension = 3

[profiles.llm.fake]
provider = "openai-compatible"
model = "fake-llm"
base_url = "http://127.0.0.1:9999/v1"
structured_output = "json_schema"

[profiles.extractor.fake]
provider = "openai-compatible"
model = "fake-ext"
base_url = "http://127.0.0.1:9999/v1"
structured_output = "json_schema"

[presets.fake]
embedding = "fake"
llm = "fake"
extractor = "fake"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDM_MODEL_PRESET", "fake")

    class _FakeLLM:
        model_name = "fake-llm"

        def generate(self, **kwargs):
            prompt_data = json.loads(kwargs["user_prompt"])
            rules = prompt_data.get("rules", [])
            return json.dumps(
                {
                    "schema_version": "4",
                    "analyses": [
                        {
                            "finding_key": rule["finding_key"],
                            "matched_statement_id": 1,
                            "condition_applicable": True,
                            "is_mandatory_condition": True,
                            "is_violation": True,
                            "explanation": "Нарушен срок отпуска",
                            "recommendation": "Увеличить до 24 дней",
                            "confidence": 0.98,
                        }
                        for rule in rules
                    ],
                    "general_summary": "Найдены нарушения",
                }
            )

    class _FakeEmb:
        model_name = "fake-emb"
        dimension = 3

        def embed_documents(self, texts):
            return [(1.0, 0.0, 0.0) for _ in texts]

        def embed_query(self, text):
            return (1.0, 0.0, 0.0)

    class _FakeEntity:
        model_name = "fake-ext"

        def extract_statements(self, text, *, source_language="auto"):
            return [
                {
                    "subject": "отпуск",
                    "statement_text": "Отпуск составляет 20 дней",
                    "constraint_json": {
                        "kind": "value",
                        "operator": "eq",
                        "value": 20,
                        "unit": "day",
                    },
                    "source_quote": "Отпуск составляет 20 дней.",
                }
            ]

    class _FakeRuleExt:
        model_name = "fake-ext"
        last_skipped_norms = ()

        def extract_rules(self, text, **kwargs):
            return [
                {
                    "subject": "продолжительность отпуска",
                    "constraint_text": "не менее 24 дней",
                    "constraint_json": {
                        "kind": "value",
                        "operator": "gte",
                        "value": 24,
                        "unit": "day",
                    },
                    "condition": "",
                    "severity": "high",
                    "source_quote": "не менее 24 дней",
                    "applicability_scope": "universal",
                    "document_types": [],
                    "applicability_confidence": 0.95,
                    "suggested_type_name": "",
                    "suggested_type_reason": "",
                }
            ]

    class _FakeClassifier:
        model_name = "fake-ext"

        def classify(self, text, **kwargs):
            return {
                "document_types": [{"code": "employment_contract", "confidence": 0.95}],
                "suggested_type_name": "",
                "suggested_type_reason": "",
            }

    monkeypatch.setattr("edm_auditor.api.app.create_llm_provider", lambda _cfg: _FakeLLM())
    monkeypatch.setattr("edm_auditor.api.app.create_embedding_provider", lambda _cfg: _FakeEmb())
    monkeypatch.setattr("edm_auditor.api.app.create_entity_extraction_provider", lambda _cfg: _FakeEntity())
    monkeypatch.setattr("edm_auditor.api.app.create_rule_extraction_provider", lambda _cfg: _FakeRuleExt())
    monkeypatch.setattr("edm_auditor.api.app.create_document_classification_provider", lambda _cfg: _FakeClassifier())

    settings = ApiSettings(
        database_url=f"sqlite:///{tmp_path / 'api_jobs.sqlite3'}",
        upload_dir=tmp_path / "uploads",
        model_config=config_file,
        rag_index_path=tmp_path / "rag.sqlite3",
        log_file=tmp_path / "debug.log",
        job_execution_mode=execution_mode,
        initial_admin_username="admin",
        initial_admin_email="admin@example.com",
        initial_admin_password="AdminPassword123!",
    )
    return create_app(settings=settings)


def _login(client: TestClient, username: str, password: str) -> None:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _create_user(admin_client: TestClient, username: str, group_name: str) -> int:
    groups = admin_client.get("/api/groups?kind=custom").json()
    group_id = next(g["id"] for g in groups if g["name"] == group_name)
    resp = admin_client.post(
        "/api/users",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "full_name": username,
            "password": "UserPassword123!",
            "must_change_password": False,
            "custom_group_ids": [group_id],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_background_legal_act_upload_sse_and_duplicate_protection(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch, execution_mode="worker")
    with TestClient(app) as client:
        _login(client, "admin", "AdminPassword123!")

        resp = client.post(
            "/api/legal-acts/upload?background=true",
            data={"code": "ACT-BG", "title": "BG Act"},
            files={
                "file": (
                    "act.txt",
                    "Статья 1. Отпуск должен составлять не менее 24 дней.".encode("utf-8"),
                    "text/plain",
                )
            },
        )
        assert resp.status_code == 202, resp.text
        body = resp.json()
        act_id = body["legal_act"]["id"]
        job_id = body["job"]["id"]
        assert body["legal_act"]["processing_status"] == "queued"
        assert body["job"]["status"] == "queued"
        assert body["job"]["can_cancel"] is True

        # Enqueueing reprocess while active job exists returns 409 with job_id.
        dup = client.post(f"/api/legal-acts/{act_id}/reprocess?background=true")
        assert dup.status_code == 409
        assert dup.json()["error"]["code"] == "job_already_running"
        assert dup.json()["error"]["job_id"] == job_id

        # Execute the job with the worker.
        assert app.state.job_worker.run_once() is True

        done = client.get(f"/api/jobs/{job_id}")
        assert done.status_code == 200
        job_data = done.json()
        assert job_data["status"] == "completed"
        assert job_data["progress_percent"] == 100
        assert job_data["result"]["rules_accepted"] == 1

        # SSE on a completed job emits the final snapshot immediately and closes cleanly.
        sse = client.get(f"/api/jobs/{job_id}/events")
        assert sse.status_code == 200
        assert sse.headers["content-type"].startswith("text/event-stream")
        assert "event: job" in sse.text
        assert '"status": "completed"' in sse.text


def test_background_audit_and_rbac_visibility_and_cancel_ownership(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch, execution_mode="worker")

    admin_client = TestClient(app)
    emp1_client = TestClient(app)
    emp2_client = TestClient(app)
    aud1_client = TestClient(app)
    aud2_client = TestClient(app)

    with admin_client, emp1_client, emp2_client, aud1_client, aud2_client:
        _login(admin_client, "admin", "AdminPassword123!")
        _create_user(admin_client, "emp1", "employee")
        _create_user(admin_client, "emp2", "employee")
        _create_user(admin_client, "aud1", "auditor")
        _create_user(admin_client, "aud2", "auditor")

        # Seed a universal active rule so automatic selection is ready.
        with app.state.session_factory.begin() as session:
            session.add(
                AuditRule(
                    rule_code="R-JOB-1",
                    subject="отпуск",
                    constraint_text="не менее 24 дней",
                    constraint_json=json.dumps(
                        {"kind": "value", "operator": "gte", "value": 24, "unit": "day"}
                    ),
                    severity="high",
                    applicability_scope="universal",
                    is_active=True,
                )
            )

        _login(emp1_client, "emp1", "UserPassword123!")
        _login(emp2_client, "emp2", "UserPassword123!")
        _login(aud1_client, "aud1", "UserPassword123!")
        _login(aud2_client, "aud2", "UserPassword123!")

        # emp1 uploads their own document.
        up = emp1_client.post(
            "/api/documents/upload",
            files={
                "file": (
                    "contract.txt",
                    "Отпуск составляет 20 дней.".encode("utf-8"),
                    "text/plain",
                )
            },
        )
        assert up.status_code == 201, up.text
        doc_id = up.json()["id"]

        # aud1 enqueues a background audit on emp1's document.
        enq = aud1_client.post(f"/api/documents/{doc_id}/audit?background=true", json={})
        assert enq.status_code == 202, enq.text
        audit_job_id = enq.json()["id"]
        assert enq.json()["can_cancel"] is True
        assert enq.json()["created_by_username"] == "aud1"

        # admin enqueues a background legal act job.
        act_enq = admin_client.post(
            "/api/legal-acts/upload?background=true",
            data={"code": "ACT-RBAC", "title": "RBAC Act"},
            files={"file": ("a.txt", "Статья 1. Отпуск не менее 24 дней.".encode("utf-8"), "text/plain")},
        )
        assert act_enq.status_code == 202
        act_job_id = act_enq.json()["job"]["id"]

        # emp1 CAN see the audit job on their own document in /api/jobs, CANNOT see the legal act job, CANNOT cancel.
        emp1_jobs = emp1_client.get("/api/jobs").json()
        assert [j["id"] for j in emp1_jobs] == [audit_job_id]
        assert emp1_jobs[0]["can_cancel"] is False
        assert emp1_client.get(f"/api/jobs/{act_job_id}").status_code == 404
        assert emp1_client.post(f"/api/jobs/{audit_job_id}/cancel").status_code == 403

        # emp2 CANNOT see emp1's document job at all (IDOR -> 404).
        assert emp2_client.get("/api/jobs").json() == []
        assert emp2_client.get(f"/api/jobs/{audit_job_id}").status_code == 404

        # aud2 CAN see both jobs, but CANNOT cancel aud1's audit job (only own jobs!).
        aud2_jobs = aud2_client.get("/api/jobs").json()
        assert {j["id"] for j in aud2_jobs} == {audit_job_id, act_job_id}
        aud2_audit_view = aud2_client.get(f"/api/jobs/{audit_job_id}").json()
        assert aud2_audit_view["can_cancel"] is False
        assert aud2_client.post(f"/api/jobs/{audit_job_id}/cancel").status_code == 403

        # admin CAN cancel aud1's job even though admin did not create it!
        admin_view = admin_client.get(f"/api/jobs/{audit_job_id}").json()
        assert admin_view["can_cancel"] is True
        cancelled = admin_client.post(f"/api/jobs/{audit_job_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        # Document status must have been restored from processing -> uploaded.
        assert aud1_client.get(f"/api/documents/{doc_id}").json()["status"] == "uploaded"

        # aud2 CAN retry the cancelled audit job (creates a new job owned by aud2).
        retried = aud2_client.post(f"/api/jobs/{audit_job_id}/retry")
        assert retried.status_code == 202, retried.text
        new_job_id = retried.json()["id"]
        assert new_job_id != audit_job_id
        assert retried.json()["created_by_username"] == "aud2"
        assert retried.json()["can_cancel"] is True

        # Run worker until queue drains -> both legal act and retried audit complete!
        while app.state.job_worker.run_once():
            pass

        completed = aud2_client.get(f"/api/jobs/{new_job_id}").json()
        assert completed["status"] == "completed"
        assert completed["result"]["report_id"] is not None
        assert completed["result"]["total_findings"] >= 1
