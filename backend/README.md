# EDM-Auditor backend

A REST API that audits electronic documents against legal acts. It extracts checkable rules from a
legal act with a language model, selects the rules that apply to a document, checks the document
with code, and asks the model to confirm and explain the results.

Audit output is a technical automated check. It does not replace review by a qualified legal
professional.

## How it works

1. **Legal act upload.** A TXT act is parsed into chapters, articles, points and subpoints, and
   chunks are packed from whole units (`legal_structure.py`); headings and list lead-ins that stay in
   another chunk go to the model as context it must not quote. The model returns rules for each chunk
   with an exact quote of the norm, `subject`, `constraint_text`, optional structured `constraint`
   (`value`, `frequency`, or `day_of_month`), optional `condition`, severity, and document types; the
   location of the norm, such as «гл. 2, п. 6», is computed from the structure.
   Valid chunks are published immediately (`completed` or `partial`), failed chunks can be retried
   individually, and non-checkable norms are recorded as `skipped_norms` in diagnostics.
2. **Document upload.** The parser extracts the text of a TXT, DOCX or text-layer PDF file. The model
   chooses the document type from the catalog. A choice below the confidence threshold needs a
   person's confirmation.
3. **Rule selection.** The resolver selects the rules for the document. Preview the result with
   `POST /api/documents/{id}/audit/preview`. Each report stores the selection it used.
4. **Audit.** The document is split into statements (`DocumentStatement`) once and cached. `RuleMatcher`
   matches statements to rules using subject embeddings and the LLM: structured constraints are checked
   by code (`compare_structured`, `evaluation_mode="structured"`) and explained by the model, while text
   constraints are evaluated by the model (`"model"` or `"missing"`).

No substitute exists for the models. If a required model call fails, the audit stops, no report is
saved and the document status becomes `error`. The model cannot change the severity or the source
range of a finding, and the server builds the legal references from the rule itself.

## Setup

To run the whole system in Docker, see [`docs/docker.md`](../docs/docker.md).

Python 3.11 or newer is required. Run all commands from `backend/`:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
cp .env.example .env    # set EDM_MODEL_PRESET, API key, and EDM_INITIAL_ADMIN_*
alembic upgrade head
# Optional if EDM_INITIAL_ADMIN_* are not set in .env:
python -m edm_auditor.auth.cli create-super-admin --username admin --email admin@example.com --password "change-me-123"
uvicorn edm_auditor.api.app:create_app --factory --reload
```

OpenAPI documentation is available at <http://127.0.0.1:8000/docs> (set `EDM_EXPOSE_DOCS=false` in
production). Every `/api/*` endpoint except `/api/auth/login` and `/api/auth/logout` requires an active
HttpOnly cookie session (`edm_session`) and server-side group permissions (Linux-style union of personal
and custom groups).

For debugging and `curl` requests, see [`docs/DEBUG.md`](../docs/DEBUG.md); synthetic acts and
documents live in [`evaluation/corpus/`](evaluation/corpus/).

## Configuration

The API loads `.env` automatically. Variables already set in the shell take precedence, so a different
`GEMINI_API_KEY` in your shell profile hides the one in `.env`. In that case run
`set -a; source .env; set +a` before starting the server. Never commit `.env` or real API keys.

| Variable               | Default                              | Purpose                                         |
|------------------------|--------------------------------------|-------------------------------------------------|
| `EDM_MODEL_PRESET`     | none, required                       | Model preset from `config/models.toml`          |
| `GEMINI_API_KEY`       | none                                 | Key for the `google-ai-studio` preset           |
| `OPENROUTER_API_KEY`   | none                                 | Key for the `openrouter` preset                 |
| `EDM_MODEL_CONFIG`     | `config/models.toml`                 | Path to the model configuration                 |
| `EDM_DATABASE_URL`     | `sqlite:///data/edm_auditor.sqlite3` | Database URL for the API and Alembic (`postgresql+psycopg://...` in Docker) |
| `EDM_DB_POOL_SIZE`     | `5`                                  | SQLAlchemy connection pool size for PostgreSQL  |
| `EDM_DB_MAX_OVERFLOW`  | `10`                                 | Max overflow connections for PostgreSQL         |
| `EDM_UPLOAD_DIR`       | `data/uploads`                       | Directory for uploaded documents                |
| `EDM_MAX_UPLOAD_BYTES` | `20971520`                           | Upload size limit                               |
| `EDM_SOURCE_LANGUAGE`  | `auto`                               | Legal act language: `auto`, `ru` or `en`        |
| `RAG_INDEX_PATH`       | `data/rag-index.sqlite3`             | RAG index file (SQLite mode only; PostgreSQL uses `rag_vectors`) |
| `EDM_DATABASE_PATH`    | `data/edm_auditor.sqlite3`           | Fallback SQLite file for RAG CLI when `EDM_DATABASE_URL` is unset |
| `EDM_LOG_FILE`                | `data/debug.log`                     | Detailed request log (cookies/passwords redacted)            |
| `EDM_TRACE_LOG_BODIES`        | `false`                              | Log non-sensitive request/response bodies to `debug.log`     |
| `EDM_AUTH_COOKIE_NAME`        | `edm_session`                        | HttpOnly session cookie name                                 |
| `EDM_AUTH_COOKIE_SECURE`      | `false`                              | Set `Secure` flag on session cookie (enable behind HTTPS)    |
| `EDM_AUTH_SESSION_TTL_HOURS`  | `24`                                 | Server-side session lifetime in hours                        |
| `EDM_TRUSTED_ORIGINS`         | empty                                | Comma-separated trusted `Origin` values for CSRF checks      |
| `EDM_EXPOSE_DOCS`             | `true`                               | Expose `/docs`, `/redoc`, `/openapi.json`                    |
| `EDM_INITIAL_ADMIN_USERNAME`  | none                                 | Optional idempotent bootstrap `super-admin` username         |
| `EDM_INITIAL_ADMIN_EMAIL`     | none                                 | Optional idempotent bootstrap `super-admin` email            |
| `EDM_INITIAL_ADMIN_PASSWORD`  | none                                 | Optional idempotent bootstrap `super-admin` password         |
| `EDM_JOB_EXECUTION_MODE`      | `embedded`                           | Background jobs mode: `embedded` (local thread), `worker` (Docker service), `inline` |
| `EDM_JOB_POLL_INTERVAL_SECONDS` | `1.0`                              | Worker queue polling interval in seconds                     |
| `EDM_JOB_LEASE_TIMEOUT_SECONDS` | `120.0`                            | Stale heartbeat recovery timeout in seconds                  |
| `EDM_WORKER_CONCURRENCY`      | `1`                                  | Number of concurrent worker threads in `edm_auditor.jobs.worker` |

Models, limits and presets are described in
[`docs/model-configuration.md`](../docs/model-configuration.md).

## Database

The API uses PostgreSQL 17 with `pgvector` (via `psycopg` v3, SQLAlchemy 2, and Alembic) in Docker
and supports SQLite as a lightweight fallback for unit tests and offline experiments. Alembic reads
`EDM_DATABASE_URL` from the environment or `backend/.env` automatically. The server refuses to start
on an outdated schema and names the command to run:

```bash
alembic upgrade head
```

To migrate existing SQLite data (and optionally `rag-index.sqlite3`) into PostgreSQL:

```bash
python -m edm_auditor.database.migrate_sqlite_to_pg \
  --source sqlite:///data/edm_auditor.sqlite3 \
  --target postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor \
  --truncate
```

To run PostgreSQL + `pgvector` integration tests against a running database:

```bash
EDM_TEST_DATABASE_URL=postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor_test \
  pytest tests/database/test_postgresql_integration.py -v
```

`alembic.ini` sets the database path directly and ignores `EDM_DATABASE_URL`: the commands above always
change `data/edm_auditor.sqlite3`. To migrate another file, create an `alembic.config.Config` and set
`sqlalchemy.url` on it, as `tests/database/test_migrations.py` does.

## API

Paginated lists accept `limit` (up to 100) and `offset`, and return the total in the `X-Total-Count`
header.

### Documents and audit

| Method and path                            | Purpose                                        |
|--------------------------------------------|------------------------------------------------|
| `GET /health`                              | Service check                                  |
| `POST /api/documents/upload`               | Upload a file (`file`, optional `title`)       |
| `GET /api/documents`                       | List documents with `latest_report`, paginated |
| `GET /api/documents/{id}`                  | Document with its `text`                       |
| `DELETE /api/documents/{id}`               | Delete a document, its reports and its file    |
| `POST /api/documents/{id}/classify`        | Determine the document type again              |
| `PATCH /api/documents/{id}/classification` | Confirm the document types manually            |
| `POST /api/documents/{id}/audit/preview`   | Show the rules an audit would use              |
| `POST /api/documents/{id}/audit`                             | Run an audit (`?background=true` returns `202` `JobResponse`) |
| `GET /api/documents/{id}/report`                             | Latest report, or the one set by `report_id`   |
| `PATCH /api/documents/{id}/statements/{statement_id}/link`   | Manually link or unlink a statement to a rule  |
| `GET /api/reports`                                           | List reports, paginated. Filter: `document_id` |
| `GET /api/reports/{id}`                    | One report (includes `latest_resolution`)      |
| `GET /api/reports/{id}/resolutions`        | Auditor resolutions history for the report     |
| `POST /api/reports/{id}/resolutions`       | Record an auditor resolution (`resolutions.write`) |
| `GET /api/reports/{id}/export`             | Download the report as a file, see below       |

### Background jobs

Long-running operations (`POST /api/legal-acts/upload`, `POST /api/legal-acts/{id}/reprocess`,
`POST /api/documents/{id}/audit`, `POST /api/documents/{id}/statements/extract`) accept
`?background=true` and return `202 Accepted` with a persistent job record.

| Method and path               | Purpose                                                                |
|-------------------------------|------------------------------------------------------------------------|
| `GET /api/jobs`               | List visible jobs (filters: `status`, `active_only`, `job_type`, `target_type`, `target_id`) |
| `GET /api/jobs/{id}`          | Job status, progress (`current`/`total`/`percent`), stage, result, and `can_cancel`/`can_retry` |
| `GET /api/jobs/{id}/events`   | Server-Sent Events (`text/event-stream`) stream of live progress updates |
| `POST /api/jobs/{id}/cancel`  | Cooperatively cancel own job (or any visible job for admins)           |
| `POST /api/jobs/{id}/retry`   | Re-enqueue a failed or cancelled job (resumes unfinished legal-act chunks by default) |

### Authentication, users, and groups

| Method and path                         | Purpose                                                                      |
|-----------------------------------------|------------------------------------------------------------------------------|
| `POST /api/auth/login`                  | Authenticate with username/email + password, sets `HttpOnly` session cookie  |
| `POST /api/auth/logout`                 | Revoke current session and clear cookie                                      |
| `POST /api/auth/logout-all`             | Revoke all sessions of the current user                                      |
| `GET /api/auth/me`                      | Current user profile, groups, and effective permissions                      |
| `POST /api/auth/change-password`        | Change own password (clears `must_change_password`, revokes other sessions)  |
| `POST /api/auth/transfer-super-admin`   | Atomically transfer the single `super-admin` status (password-confirmed)     |
| `GET /api/auth/audit-log`               | Security audit log, paginated (`users.manage` or `groups.manage`)            |
| `GET/POST /api/users`                   | List / create users with auto-created personal group (`users.manage`)        |
| `PATCH /api/users/{id}`                 | Update profile, enable/disable, or reset password (`users.manage`)           |
| `PUT /api/users/{id}/groups`            | Assign custom groups respecting privilege ceiling (`users.manage`)           |
| `POST /api/users/{id}/revoke-sessions`  | Revoke all active sessions of a user (`users.manage`)                        |
| `GET /api/permissions`                  | Catalog of the 16 RBAC permissions                                           |
| `GET/POST /api/groups`                  | List (`?kind=custom\|personal\|system`) / create custom groups               |
| `PATCH /api/groups/{id}`                | Rename or update custom group description (`groups.manage`)                  |
| `PUT /api/groups/{id}/permissions`      | Set permissions on custom or personal group (`groups.manage`)                |
| `DELETE /api/groups/{id}`               | Delete an empty custom group (`409 group_not_empty` if members exist)        |

### Rules

| Method and path                       | Purpose                                                                                                           |
|---------------------------------------|-------------------------------------------------------------------------------------------------------------------|
| `GET /api/rules`                      | List rules, paginated. Filters: `is_active`, `document_type`, `check_type`, `applicability_scope`, `legal_act_id` |
| `GET /api/rules/{id}`                 | One rule                                                                                                          |
| `POST /api/rules`                     | Create a rule                                                                                                     |
| `PATCH /api/rules/{id}`               | Change `name`, `description`, `severity`, `check_type`, `parameters` or `is_active`                               |
| `PATCH /api/rules/{id}/applicability` | Set the scope and document types manually                                                                         |
| `DELETE /api/rules/{id}`              | Delete a rule; its findings stay in reports                                                                       |

Check types and their parameters:

| `check_type` | `parameters`                                                                                |
|--------------|---------------------------------------------------------------------------------------------|
| `keyword`    | `keywords`, optional `mode` (`forbidden`, `required`), `match` (`literal`, `stem`, `regex`) |
| `regex`      | `pattern`                                                                                   |
| `numeric`    | `entity` (`number`, `duration`, `money`, `percent`) with `min` and/or `max`                 |
| `date`       | `before` and/or `after` as ISO dates                                                        |
| `duration`   | `min_days` and/or `max_days`                                                                |

A rule whose document types are all deactivated cannot be enabled: change its applicability or reactivate a
type first. Rules can also store `subject`, `constraint_text`, `condition`, and an optional structured
`constraint` (`value`, `frequency`, or `day_of_month`) used by statement matching.
A manually created rule may also have a `recommendation` parameter. Semantic rules are not executed
in this version, so the model cannot create them and the API refuses them.

### Legal acts

| Method and path                        | Purpose                                                   |
|----------------------------------------|-----------------------------------------------------------|
| `GET /api/legal-acts`                  | List acts without their text, paginated. Filter: `search` |
| `POST /api/legal-acts`                 | Create an act from JSON; rules are not extracted          |
| `POST /api/legal-acts/upload`          | Upload a TXT act and extract its rules                    |
| `GET /api/legal-acts/{id}`             | Act with its text                                         |
| `GET /api/legal-acts/{id}/diagnostics` | Extraction result of each chunk                           |
| `POST /api/legal-acts/{id}/reprocess`  | Extract rules again (`only_failed`, `chunk_id` optional)  |
| `PATCH /api/legal-acts/{id}`           | Change an act                                             |
| `DELETE /api/legal-acts/{id}`          | Delete an act with its rules; findings stay in reports    |

Changing the text of a processed act sets its status to `needs_reprocessing`. Full `reprocess` replaces
the act's rules and loses manual changes to them (including `is_active` and applicability), while
selective reprocessing (`only_failed=true` or `chunk_id=...`) keeps already published rules from other
chunks. Findings in earlier reports keep their stored rule details.

Changes to acts and to fields used for search rebuild the RAG index, which calls the embedding model.

### Document types

| Method and path                                    | Purpose                                           |
|----------------------------------------------------|---------------------------------------------------|
| `GET /api/document-types`                          | List the catalog (`include_inactive` is optional) |
| `POST /api/document-types`                         | Add a type                                        |
| `PATCH /api/document-types/{code}`                 | Change the name or description                    |
| `DELETE /api/document-types/{code}`                | Deactivate a type that is not in use              |
| `GET /api/document-type-suggestions`               | List new types suggested by the model             |
| `POST /api/document-type-suggestions/{id}/accept`  | Add a suggested type to the catalog               |
| `POST /api/document-type-suggestions/{id}/dismiss` | Dismiss a suggestion                              |

The model only suggests new types. A person decides whether to add them.

### Rule selection

The body of an audit or a preview request is optional. Without one, the `automatic` mode is used.

| `selection_mode` | Rules used                                                                        |
|------------------|-----------------------------------------------------------------------------------|
| `automatic`      | Universal rules and rules of the confirmed types; `legal_act_ids` narrows them    |
| `manual`         | Only `included_rule_ids` and the rules of `legal_act_ids`                         |
| `combined`       | The automatic set plus the manual choice                                          |
| `all`            | All active rules; requires `"confirm_all": true`, and false findings are possible |

`excluded_rule_ids` always wins, and inactive rules never run. Rules with the `manual_only` scope run
only through `included_rule_ids`. Without a confirmed type, the `automatic` mode responds with `409`
`audit_configuration_required`: confirm a type or choose the rules manually. RAG results are only shown
as recommendations and never select a rule.

### Report

Each item of `findings` contains:

- `start_char`, `end_char` and `quote`: the position in the `text` of the document;
- `statement_text` and `evaluation_mode` (`structured`, `model`, or `missing`): the matched document
  statement and how compliance was checked;
- `finding_key`: the key of the matching item in `neural_analyses`, which holds the explanation,
  recommendation and legal basis;
- `rule_code`, `rule_name`, `legal_act_code`, `legal_act_title` and `norm_quote`: copies stored in the
  report, available after the rule or act is deleted. They can be empty in reports created before
  these fields existed, if the rule or act had already been deleted.

`summary.matching.pairs` maps each extracted statement to its matched rule (or `null`).
`summary.rejected_candidates` lists the findings the model rejected, with its reason.
`summary.diagnostics` lists rules that could not be evaluated. `selection` stores the rule selection.

### Report export

`GET /api/reports/{id}/export?format=html&timezone=Europe/Minsk` returns the report as one HTML file
with its styles: the document text with numbered highlights, the findings with norms and
recommendations, and the applied rules without findings. It opens offline and can be printed or saved
as PDF from the browser. `timezone` is an IANA zone for the dates, `UTC` by default; the interface sends
the zone of the browser. The file name comes in `Content-Disposition` (`filename*` in UTF-8).

Only `html` is supported now. PDF and an annotated DOCX are planned for the diploma project and are
added as renderers in `src/edm_auditor/report_export/`. The texts of the file are in
`report_export/labels.py`.

### Errors

Every error has the same form: `{"error": {"code": "...", "message": "..."}}`.

| Status | Codes                                                                                                                                                                                                                                                                                                                                            |
|--------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 400    | `empty_document`, `invalid_document`, `document_access_error`, `document_parse_error`                                                                                                                                                                                                                                                            |
| 404    | `document_not_found`, `report_not_found`, `rule_not_found`, `legal_act_not_found`, `document_type_not_found`, `document_type_suggestion_not_found`, `not_found`                                                                                                                                                                                  |
| 409    | `audit_configuration_required`, `no_applicable_rules`, `rule_conflict`, `rule_document_types_inactive`, `legal_act_conflict`, `document_type_conflict`, `document_type_in_use`, `document_type_suggestion_closed`                                                                                                                                |
| 413    | `document_too_large`, `document_too_large_for_audit`                                                                                                                                                                                                                                                                                             |
| 415    | `unsupported_document_format`, `unsupported_legal_act_format`                                                                                                                                                                                                                                                                                    |
| 422    | `validation_error`, `invalid_severity`, `invalid_check_type`, `unsupported_check_type`, `invalid_rule_parameters`, `invalid_applicability_scope`, `unknown_document_type`, `reserved_document_type`, `unknown_rule`, `unknown_legal_act`, `all_mode_not_confirmed`, `audit_configuration_error`, `unsupported_export_format`, `invalid_timezone` |
| 429    | `model_rate_limited`: repeat the request in a minute                                                                                                                                                                                                                                                                                             |
| 503    | `model_provider_error`, `classification_model_error`, `rule_extraction_error`, `rag_index_error`                                                                                                                                                                                                                                                 |
| 504    | `model_timeout`: repeat the request                                                                                                                                                                                                                                                                                                              |
| 500    | `internal_error`, `rule_persistence_error`, `invalid_report_summary`, `invalid_rule_parameters` for damaged stored data                                                                                                                                                                                                                          |

`rag_index_error` means the change was saved, but the search index was not rebuilt.

## Tests

```bash
pytest -q
```

The suite needs no network, credentials or real legal documents. Test doubles for the models are in
`tests/fakes.py`, and `tests/fixtures/recorded_gemini_audit.json` holds recorded Gemini responses for
the regression test.

## Source layout

| Path                                 | Contents                                                 |
|--------------------------------------|----------------------------------------------------------|
| `src/edm_auditor/api/`               | FastAPI application, schemas, errors, upload storage     |
| `src/edm_auditor/document_parser/`   | Text extraction from TXT, DOCX and PDF                   |
| `src/edm_auditor/classification/`    | Document type catalog and classification                 |
| `src/edm_auditor/applicability/`     | Rule scope and rule selection                            |
| `src/edm_auditor/audit_engine/`      | Rule checks, model interpretation, report storage        |
| `src/edm_auditor/rag/`               | Chunking, vector index, search and its command line tool |
| `src/edm_auditor/report_export/`     | Report export to a file (HTML)                           |
| `src/edm_auditor/evaluation/`        | Benchmark corpus, runner, and quality metrics            |
| `src/edm_auditor/database/`          | SQLAlchemy models and the document repository            |
| `src/edm_auditor/model_providers.py` | Model clients, prompts and response schemas              |
| `src/edm_auditor/rule_validation.py` | Validation of generated and manual rules                 |
| `migrations/`                        | Alembic migrations                                       |
| `config/models.toml`                 | Model profiles, presets and limits                       |

## Document parser

The parser supports UTF-8 `.txt`, `.docx` and text-layer `.pdf` files. Scanned PDFs need OCR, which is
not implemented. It can be used without the API:

```python
from edm_auditor.document_parser import parse_document

document = parse_document("contract.pdf")
print(document.text)
for paragraph in document.paragraphs:
    print(paragraph.index, paragraph.start_char, paragraph.end_char, paragraph.page_number)
```

Parser exceptions are `UnsupportedDocumentFormat`, `DocumentNotFound`, `InvalidDocument`,
`TextLayerRequired` and `DocumentTooLarge`. The API turns them into the `400`, `413` and `415` errors
above. Legal acts must be TXT files.

## RAG index

The API rebuilds the index after changes to legal acts and rules. If the embedding model fails, the
rebuild fails and the previous index stays active. The index can also be used directly with the
embedding model of the selected preset:

```bash
python -m edm_auditor.rag build
python -m edm_auditor.rag count
python -m edm_auditor.rag search "annual leave" -k 5 --threshold 0.1
```

After changing the embedding model or its dimension, rebuild the index: an incompatible index is
rejected.

## Limitations

- Large legal acts still face rate limits on a free model plan, though partial publishing (`partial`)
  and selective chunk reprocessing (`only_failed=true` / `chunk_id=...`) keep completed chunks intact.
- Condition applicability for rules is assessed by the model during statement matching; if the model
  misses an unstated mandatory requirement, it is not reported as `missing`.
- The model's verdicts and severity stability were checked only on `evaluation/corpus/`.
- Legal act codes are unique only at the API level, with no database constraint.
- Reports are exported only as HTML; PDF and an annotated DOCX are planned for the diploma project.
- The database created by the server itself has no `alembic_version` table; see
  [`docs/DEBUG.md`](../docs/DEBUG.md) before running migrations on it.

See [`docs/TODO.md`](../docs/TODO.md) for the plan and [`docs/DEVLOG.md`](../docs/DEVLOG.md) for the
current state.

The examples are synthetic and are not legal advice. Check the source, version and jurisdiction of
real legal acts before loading them.
