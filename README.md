# EDM-Auditor

[![CI](https://github.com/froonn/EDM-Auditor/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/froonn/EDM-Auditor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**English** | [Русская версия](README.ru.md)

Automated compliance auditing platform for electronic documents against regulatory legal acts of the Republic of Belarus.

Users upload legal acts, an LLM extracts verifiable compliance rules with exact statutory citations, and the system audits uploaded documents (employment contracts, orders, agreements) against those rules. Violations are highlighted directly in the document text with the governing norm, model explanation, remediation advice, and auditor resolution workflow.

![Audit workspace](docs/screenshots/audit.png)

*Audit workspace: highlighted document text on the left, selected violation card with statutory citation, model explanation, and remediation guidance on the right.*

> Audit results are an automated technical check and do not replace formal legal review.

## Key Features

- **Document Ingestion & Classification** — Drag-and-drop upload for TXT, DOCX, and text-layer PDF files. An LLM classifies each document type, while low-confidence classifications are routed for human confirmation.
- **Legal Act Rule Extraction** — Extracts structured rules from uploaded legal acts with verbatim statutory quotes, subject, constraint text, optional condition, structured parameters (`value`, `frequency`, `day_of_month`), severity, and applicable document types. Successful chunks are published incrementally; failed chunks can be retried without losing manual edits.
- **Hybrid Audit Engine & RAG (`pgvector`)** — Parses document statements once (`document_statements`), matches rules via cosine similarity (`pgvector` HNSW index), evaluates structured constraints deterministically in code, uses the LLM for textual constraints, flags missing mandatory clauses, and supports auditor resolutions and manual binding overrides.
- **Authentication & Group-Based RBAC** — Server-side HttpOnly cookie sessions (`user_sessions`), Argon2id password hashing, Linux-style group permissions (`super-admin`, `admin`, `auditor`, `lawyer`, `employee`, plus personal groups), permission ceilings, IDOR isolation (`404`), and a security audit log (`auth_audit_log`).
- **Background Job Queue & Live Progress** — Persistent PostgreSQL job queue (`SELECT ... FOR UPDATE SKIP LOCKED`), lease heartbeats with stale-job recovery, dedicated Docker `worker` container (or embedded local thread), live SSE progress streaming (`/api/jobs/{id}/events`) with cooperative cancellation, and cross-process LLM provider RPM rate limiting with `429`/`503` retries.
- **Standalone HTML Reports** — Single-file offline report containing the audit summary, highlighted document text, and violation cards, ready for printing or saving as PDF from the browser.

## Tech Stack

| Layer | Technologies |
|---|---|
| Backend | Python 3.13, FastAPI, SQLAlchemy 2, Alembic, Pydantic v2, Argon2id |
| Database & Vector Search | PostgreSQL 17, `pgvector` (HNSW), SQLite (isolated unit tests) |
| LLM & Embeddings | Google Gemini (`google-ai-studio`), OpenRouter, LM Studio (OpenAI-compatible) |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS, TanStack Query, Vitest |
| Infrastructure & CI | Docker Compose (`postgres`, `backend`, `worker`, `frontend`/Nginx), GitHub Actions |

## How It Works

```mermaid
flowchart LR
    A["Legal Act (TXT)"] -->|LLM extracts rules| R[("Rules + pgvector")]
    D["Document (TXT, DOCX, PDF)"] -->|LLM classifies & extracts statements| S["Rule Selection"]
    R --> S
    S --> C["Deterministic Checks & RAG Matching"]
    C -->|candidates| M["LLM Evaluation & Explanation"]
    M --> P["Audit Report: Highlights, Norms, Resolutions"]
```

Model providers are configured through presets. The default preset uses Google Gemini (`gemini-3.5-flash-lite` and `gemini-embedding-2` embeddings), which works with a free Google AI Studio key. Presets for LM Studio and OpenRouter are also included — see [`docs/model-configuration.md`](docs/model-configuration.md) (RU).

## Screenshots

<details>
<summary>View all UI and HTML report screenshots</summary>

![Documents list](docs/screenshots/documents.png)

*Documents: drag-and-drop upload and document list with latest audit summary by severity.*

![Audit configuration](docs/screenshots/audit-config.png)

*Audit configuration: document type confirmation, rule selection mode, and rule preview.*

![Legal act page](docs/screenshots/legal-act.png)

*Legal act page: full act text alongside rules extracted by the LLM.*

![Rules catalog](docs/screenshots/rules.png)

*Rules catalog: filtering, severity levels, and toggling active rules.*

![Rule editor](docs/screenshots/rule-edit.png)

*Rule editor: check parameters, verbatim statutory quote, and document-type applicability.*

![HTML report summary](docs/screenshots/report-html-summary.png)

*Standalone HTML report: audit summary and document text with numbered highlights.*

![HTML report findings](docs/screenshots/report-html-findings.png)

*Standalone HTML report: violation cards and passed rules.*

</details>

## Quick Start

### Docker Compose (Recommended)

Requires Docker with Docker Compose v2 and access to an LLM provider configured in `backend/.env`:

| Preset | Provider | Requirements |
|---|---|---|
| `google-ai-studio` | Google Gemini (free tier supported) | `GEMINI_API_KEY` |
| `openrouter` | OpenRouter + local embedding server | `OPENROUTER_API_KEY` and local model server |
| `lm-studio` | Local models via LM Studio | Running LM Studio server |

Custom OpenAI-compatible endpoints can also be added as presets — see [`docs/model-configuration.md`](docs/model-configuration.md) (RU), [`backend/.env.example`](backend/.env.example), and [`backend/README.md`](backend/README.md#configuration).

```bash
cp backend/.env.example backend/.env
# Set EDM_MODEL_PRESET=google-ai-studio and GEMINI_API_KEY in backend/.env
# Optionally set EDM_INITIAL_ADMIN_USERNAME / EMAIL / PASSWORD for initial super-admin bootstrap
docker compose up --build -d
```

Out of the box in Docker, only `google-ai-studio` works directly because `lm-studio` and `openrouter` point to `localhost` for local embeddings (workarounds are described in [`docs/docker.md`](docs/docker.md#ограничения) (RU)). All presets work in local development without Docker.

The web UI is available at <http://localhost:8088> and the API docs at <http://localhost:8088/docs>. PostgreSQL data and uploaded files persist in Docker volumes across restarts. Stop the stack with `docker compose down`.

### Local Development (Without Docker)

Requires Python 3.11+ (3.13 recommended) and Node.js 22.22+:

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[test]"
cp .env.example .env    # set preset and API key
alembic upgrade head
uvicorn edm_auditor.api.app:create_app --factory --reload
```

```bash
cd frontend
npm install
npm run dev             # http://localhost:5173
```

### Trying Your First Audit

Synthetic legal acts (`acts/`) and sample documents (`documents/`, both compliant and violating) are included in [`backend/evaluation/corpus/`](backend/evaluation/corpus/):

1. Open **Legal Acts** and upload `acts/remote_work.txt`, then review the extracted rules.
2. Open **Documents** and upload `documents/remote_violating.txt`.
3. Run an audit: the system flags violations for notice period, compensation amount, and missing work schedule.
4. Export the report via **Download HTML**.

> On the free Gemini tier (15 RPM), the built-in cross-process rate limiter throttles requests automatically (`requests_per_minute = 14`), so large acts process cleanly in the background.

## Testing & CI

The test suite requires no network access, API keys, or external models:

```bash
# Backend unit & API tests (SQLite)
cd backend && pytest -q

# Include live PostgreSQL 17 + pgvector + SKIP LOCKED integration tests
cd backend && EDM_TEST_DATABASE_URL="postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor_test" pytest -q

# Frontend typecheck, unit tests (Vitest), and production build
cd frontend && npm run typecheck && npm test && npm run build
```

GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs three parallel jobs on every push and pull request:
- **`backend`** — Python 3.13, `pgvector/pgvector:pg17` service container, `alembic upgrade head`, and full `pytest` suite (SQLite + PostgreSQL 17 integration tests);
- **`frontend`** — Node.js 22, `npm ci`, `npm run typecheck`, `npm test`, and `npm run build`;
- **`docker`** — `docker compose config -q` validation and Buildx image builds for `backend` and `frontend` with GHA layer caching.

## Project Structure

| Path | Description |
|---|---|
| [`backend/`](backend/README.md) | FastAPI API, document parsers, rule extraction, audit engine, RAG (`pgvector`), RBAC, background worker |
| [`frontend/`](frontend/README.md) | React 19 + TypeScript + Vite + Tailwind CSS web application |
| [`docker-compose.yml`](docker-compose.yml) | Full 4-service stack (`postgres`, `backend`, `worker`, `frontend`) |
| [`.github/workflows/ci.yml`](.github/workflows/ci.yml) | GitHub Actions CI pipeline |
| [`docs/`](docs/) | Specifications, database schema, architecture plans, and development log |

## Documentation

| File | Contents |
|---|---|
| [`README.ru.md`](README.ru.md) | Full Russian version of this README (RU) |
| [`docs/DATABASE.md`](docs/DATABASE.md) | Database schema reference: all 24 tables, Mermaid ER diagrams, constraints, and Alembic migrations (RU) |
| [`docs/docker.md`](docs/docker.md) | Docker Compose deployment, data migration, and limitations (RU) |
| [`docs/model-configuration.md`](docs/model-configuration.md) | LLM/embedding profiles, presets, and rate limits (RU) |
| [`docs/DEBUG.md`](docs/DEBUG.md) | Debugging and working with the API via `curl` (RU) |
| [`docs/TASK.md`](docs/TASK.md) | Technical specification and requirement checklist (RU) |
| [`docs/DEVLOG.md`](docs/DEVLOG.md) | Current state, known issues, and chronological development log (RU) |
| [`docs/TODO.md`](docs/TODO.md) | Remaining and deferred tasks (RU) |
| [`docs/DIPLOMA.md`](docs/DIPLOMA.md) | Roadmap of features planned for the diploma thesis (RU) |
| [`backend/README.md`](backend/README.md) | Backend architecture, configuration, and API overview |
| [`frontend/README.md`](frontend/README.md) | Frontend architecture and coding conventions |

## Known Limitations

- **Large legal acts on free LLM tiers:** Very large acts (e.g., an entire Labor Code) take longer under free-tier RPM/RPD quotas, though chunked background processing and per-chunk retry mitigate transient failures.
- **Textual rule accuracy:** Textual (non-structured) rules rely on LLM judgment; on the labeled evaluation corpus, precision and recall for textual rules reached `0.83`. Open improvements are tracked in [`docs/TODO.md`](docs/TODO.md) (RU).
- **Diploma roadmap:** Semantic auditing, fact extraction, document builder, digital signatures (EDS), and PDF/DOCX export with comments are planned for the diploma phase — see [`docs/DIPLOMA.md`](docs/DIPLOMA.md) (RU).

## License

This project is licensed under the [MIT License](LICENSE).
