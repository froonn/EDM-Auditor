# EDM-Auditor

[![CI](https://github.com/froonn/EDM-Auditor/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/froonn/EDM-Auditor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](backend/pyproject.toml)

**English** | [Русский](README.ru.md)

**EDM-Auditor** is a self-hosted web platform for automated compliance auditing of electronic documents against regulatory legal acts of the Republic of Belarus. Users upload legal acts, an LLM extracts structured compliance rules with verbatim statutory citations, and a hybrid engine (`PostgreSQL 17` + `pgvector` HNSW + deterministic evaluators + LLM reasoning) audits uploaded documents (`TXT`, `DOCX`, `PDF`), highlighting violations directly in the source text with statutory norms, explanations, remediation guidance, auditor resolutions, and standalone offline HTML reports.

![EDM-Auditor Audit Workspace](docs/screenshots/audit.png)

> **Note:** Audit results are an automated technical check and do not replace formal legal review.

## Key Features

- **Document Ingestion & Classification:** Drag-and-drop upload for `TXT`, `DOCX`, and text-layer `PDF` files (up to `20 MiB`). An LLM classifies each document type against a managed catalog; low-confidence classifications (`< 0.7`) and new type suggestions are routed for human confirmation.
- **Legal Act Rule Extraction & Partial Recovery:** Splits legal acts structurally into chunks (`4 000` chars) and extracts verifiable rules with verbatim statutory quotes, `subject`, `constraint_text`, optional `condition`, structured parameters (`value`, `frequency`, `day_of_month`), severity, and applicable document types. Successful chunks are published incrementally; failed chunks can be retried independently without overwriting manual edits.
- **Hybrid Audit Engine & RAG (`pgvector`):** Parses document statements once (`document_statements`) with exact character offsets and matches them against rules via cosine similarity (`pgvector` HNSW index). Evaluates structured constraints deterministically in code, delegates textual constraints to the LLM, flags missing mandatory clauses, and supports auditor resolutions plus manual statement-to-rule binding overrides.
- **Authentication & Group-Based RBAC:** Server-side `HttpOnly` cookie sessions (`user_sessions`), Argon2id password hashing, Linux-style groups (`super-admin`, `admin`, `auditor`, `lawyer`, `employee`, plus personal groups), permission ceilings, IDOR isolation (`404`), forced temporary-password change, and a security audit log (`auth_audit_log`).
- **Persistent Background Queue & Live SSE Progress:** PostgreSQL-backed job queue (`background_jobs` with `SELECT ... FOR UPDATE SKIP LOCKED`), lease heartbeats with stale-job recovery, dedicated Docker `worker` service (or embedded local thread), real-time SSE progress streaming (`/api/jobs/{id}/events`) with cooperative cancellation, and cross-process LLM provider RPM rate limiting (`ProviderRateLimiter`) with `429`/`503` retries.
- **Standalone Offline HTML Reports:** Generates a self-contained HTML report with audit summary, numbered highlights in the full document text, violation cards, and passed rules — ready for offline review, printing, or saving as PDF from any browser.

## Interface Overview

### Documents & Audit Summary
Upload `TXT`, `DOCX`, and `PDF` documents via drag-and-drop and inspect each document's latest audit summary grouped by violation severity.

![Documents List](docs/screenshots/documents.png)

### Legal Acts & Extracted Rules
Read the full uploaded legal act side-by-side with the compliance rules extracted by the LLM, retry failed chunks, or refine rules directly.

![Legal Act and Extracted Rules](docs/screenshots/legal-act.png)

### Rules Catalog & Rule Editor
Filter active rules by legal act, severity, or document type, toggle rule activation, and edit structured parameters, verbatim statutory quotes, and applicability.

![Rules Catalog](docs/screenshots/rules.png)

![Rule Editor](docs/screenshots/rule-edit.png)

### Standalone HTML Report
Export a single-file offline HTML report containing the audit summary, full document text with numbered violation highlights, detailed violation cards, and passed checks.

![HTML Report Summary and Highlighted Text](docs/screenshots/report-html-summary.png)

![HTML Report Findings and Passed Rules](docs/screenshots/report-html-findings.png)

## Architecture

```mermaid
flowchart LR
    UI["Web UI<br/>(React 19 + Vite + Nginx)"] <-->|REST + SSE| API["FastAPI Backend<br/>(Uvicorn + RBAC)"]
    API --> PARSER["Document Parsers<br/>(TXT / DOCX / PDF)"]
    API <--> DB[("PostgreSQL 17 + pgvector<br/>(24 Tables, HNSW, SKIP LOCKED)")]
    DB <-->|Claim + Lease Heartbeat| WORKER["Background Worker<br/>(edm_auditor.jobs.worker)"]
    WORKER --> EXTRACT["Rule & Statement Extractor"]
    WORKER --> AUDIT["Hybrid Audit Engine<br/>(Deterministic + RAG + LLM)"]
    EXTRACT <-->|Rate-Limited API| LLM["LLM & Embedding Providers<br/>(Gemini / OpenRouter / LM Studio)"]
    AUDIT <-->|Rate-Limited API| LLM
    API --> REPORT["Standalone HTML Exporter"]
```

Model providers are configured via presets in [`backend/config/models.toml`](backend/config/models.toml). The default `google-ai-studio` preset uses Google Gemini (`gemini-3.5-flash-lite` + `gemini-embedding-2`) and works with a free Google AI Studio key; `openrouter` and `lm-studio` presets are also included (see [`docs/model-configuration.md`](docs/model-configuration.md)).

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Backend** | Python 3.11+ (`3.13` in Docker/CI), FastAPI, Uvicorn, SQLAlchemy 2, Alembic (15 migrations), Pydantic v2, Argon2id (`argon2-cffi`), `python-docx`, `pypdf` |
| **Database & Vector Search** | PostgreSQL 17, `pgvector` (HNSW cosine index), `psycopg` v3, SQLite (fast isolated unit tests) |
| **LLM & Embeddings** | Google Gemini (`google-genai`), OpenRouter, LM Studio (any OpenAI-compatible endpoint) |
| **Frontend** | React 19, TypeScript 5.9, Vite 8, Tailwind CSS v4, TanStack Query v5, React Router v8, Radix UI, Vitest 5 |
| **Infrastructure & CI** | Docker Compose (`postgres`, `backend`, `worker`, `frontend`/Nginx), GitHub Actions (backend, frontend, Docker Buildx) |

## Engineering Guarantees

1. **Deterministic First, LLM Where Needed:** Rules with structured parameters (numeric thresholds, payment frequency, day-of-month deadlines) are evaluated deterministically in Python; LLM reasoning is reserved for textual constraints and human-readable explanations.
2. **Resilient Incremental Extraction:** Large legal acts are processed chunk-by-chunk with per-rule validation; valid chunks publish immediately, malformed structured fields degrade safely to textual rules, and failed chunks can be retried without losing manual rule edits.
3. **Crash-Safe Background Processing:** Jobs are claimed atomically via `SELECT ... FOR UPDATE SKIP LOCKED`, renewed with periodic lease heartbeats, and automatically recovered if a worker crashes, while `ProviderRateLimiter` enforces cross-process RPM quotas and `Retry-After` backoff.
4. **Defense-in-Depth Access Control:** `HttpOnly` server-side sessions, Argon2id hashes, permission ceilings on group management, owner-scoped document queries returning `404` on IDOR attempts, optional body-redacted tracing, and persistent security audit logging (`auth_audit_log`).
5. **Fail-Closed Audits & Portable Reports:** If the LLM provider fails mid-audit, the server returns `503` without saving a partial misleading report; completed reports export as single-file offline HTML with exact source-text highlights.

## Quick Start

### Option A: Docker Compose (Recommended)

Requires Docker with Docker Compose v2 and credentials for an LLM preset in `backend/.env`:

| Preset | Provider | Requirements |
| --- | --- | --- |
| `google-ai-studio` | Google Gemini (free tier supported) | `GEMINI_API_KEY` |
| `openrouter` | OpenRouter + local embedding server | `OPENROUTER_API_KEY` and local embedding server |
| `lm-studio` | Local models via LM Studio | Running LM Studio server |

```bash
git clone https://github.com/froonn/EDM-Auditor.git
cd EDM-Auditor

cp backend/.env.example backend/.env
# Set EDM_MODEL_PRESET=google-ai-studio and GEMINI_API_KEY in backend/.env
# Optionally set EDM_INITIAL_ADMIN_USERNAME / EMAIL / PASSWORD for initial super-admin bootstrap

docker compose up --build -d
```

Open the web UI at <http://localhost:8088> (API docs at <http://localhost:8088/docs>). PostgreSQL data (`edm-pgdata`) and uploaded files (`edm-data`) persist across restarts. Stop the stack with `docker compose down`.

> **Note:** Out of the box in Docker, `google-ai-studio` works directly; `lm-studio` and `openrouter` expect a local embedding server on `localhost` (container workarounds are documented in [`docs/docker.md`](docs/docker.md#ограничения)). All presets work directly in local development.

### Option B: Local Development (Without Docker)

**Prerequisites:** Python `3.11+` (`3.13` recommended) and Node.js `22.22+`.

```bash
# 1. Backend API (embedded background worker enabled by default)
cd backend
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[test]"
cp .env.example .env    # set preset, API key, and EDM_DATABASE_URL (PostgreSQL or SQLite)
alembic upgrade head
uvicorn edm_auditor.api.app:create_app --factory --reload
```

```bash
# 2. Frontend dev server (proxies /api to http://127.0.0.1:8000)
cd frontend
npm install
npm run dev             # http://localhost:5173
```

### Trying Your First Audit

Synthetic legal acts (`acts/`) and sample compliant/violating documents (`documents/`) are included in [`backend/evaluation/corpus/`](backend/evaluation/corpus/):

1. Open **Legal Acts**, upload `acts/remote_work.txt`, and review the extracted compliance rules.
2. Open **Documents** and upload `documents/remote_violating.txt`.
3. Run an audit — the engine flags violations for notice period, internet compensation, and missing work schedule.
4. Click **Download HTML** to export a standalone report.

> On the free Gemini tier (15 RPM), the built-in cross-process rate limiter (`requests_per_minute = 14`) throttles requests automatically in the background.

## Configuration

Core runtime settings are configured via `backend/.env` (full reference in [`backend/.env.example`](backend/.env.example), [`backend/README.md`](backend/README.md#configuration), and [`docs/model-configuration.md`](docs/model-configuration.md)):

| Variable | Default | Description |
| --- | --- | --- |
| `EDM_MODEL_PRESET` | `google-ai-studio` | Active model preset from `backend/config/models.toml` |
| `GEMINI_API_KEY` | — | API key for the `google-ai-studio` preset |
| `OPENROUTER_API_KEY` | — | API key for the `openrouter` preset |
| `EDM_DATABASE_URL` | `sqlite:///data/edm_auditor.sqlite3` | SQLAlchemy DB URL (Docker Compose sets PostgreSQL 17 `postgresql+psycopg://...`) |
| `EDM_JOB_EXECUTION_MODE` | `embedded` (`worker` in Docker) | Background job execution mode: `embedded`, `worker`, or `inline` |
| `EDM_MAX_UPLOAD_BYTES` | `20971520` (`20 MiB`) | Maximum uploaded document size in bytes |
| `EDM_AUTH_COOKIE_SECURE` | `false` | Set `true` behind HTTPS so session cookies include `Secure` |
| `EDM_INITIAL_ADMIN_*` | — | Optional idempotent `USERNAME` / `EMAIL` / `PASSWORD` for initial `super-admin` bootstrap |
| `EDM_PORT` | `8088` | Host HTTP port exposed by Docker Compose `frontend` service |

## Running Tests & Checks

The test suite requires no network access, API keys, or external LLMs:

```bash
# Backend unit & API tests on SQLite (416 tests; 4 PostgreSQL tests auto-skip without URL)
cd backend && pytest -q

# Full backend suite including PostgreSQL 17 + pgvector + SKIP LOCKED integration tests (420 tests)
cd backend && EDM_TEST_DATABASE_URL="postgresql+psycopg://edm:edm@127.0.0.1:5432/edm_auditor_test" pytest -q

# Frontend typecheck, unit tests (136 Vitest tests), and production build
cd frontend && npm run typecheck && npm test && npm run build
```

GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs three parallel jobs on every push and pull request:
- **`backend`** — Python 3.13, `pgvector/pgvector:pg17` service container, `alembic upgrade head`, and all `pytest` suites;
- **`frontend`** — Node.js 22, `npm ci`, `npm run typecheck`, `npm test`, and `npm run build`;
- **`docker`** — `docker compose config -q` validation and Buildx image builds for `backend` and `frontend`.

## Project Layout

```text
EDM-Auditor/
├── backend/
│   ├── src/edm_auditor/
│   │   ├── api/              # FastAPI routers, schemas, auth/CSRF middleware, SSE endpoints
│   │   ├── audit_engine/     # Hybrid audit orchestrator, deterministic & LLM evaluators
│   │   ├── applicability/    # Document-type applicability & rule selection modes
│   │   ├── auth/             # Argon2id hashing, sessions, group RBAC, security audit log
│   │   ├── classification/   # LLM document classifier & type catalog suggestions
│   │   ├── database/         # SQLAlchemy 2 ORM (24 tables), PostgreSQL/SQLite TypeDecorators
│   │   ├── document_parser/  # TXT, DOCX, PDF parsers with exact character offset tracking
│   │   ├── jobs/             # PostgreSQL SKIP LOCKED queue, worker, heartbeats, rate limiter
│   │   ├── rag/              # pgvector HNSW / SQLite vector index & semantic matching
│   │   ├── report_export/    # Self-contained offline HTML report renderer
│   │   └── evaluation/       # Corpus evaluation harness
│   ├── config/models.toml    # LLM & embedding profiles, presets, chunking & RPM limits
│   ├── migrations/           # 15 Alembic database migrations (0001–0015_background_jobs)
│   ├── evaluation/corpus/    # Synthetic legal acts, test documents, and evaluation labels
│   └── tests/                # 420 pytest unit, API, and PostgreSQL 17 integration tests
├── frontend/
│   ├── src/                  # React 19 + TypeScript SPA, TanStack Query, Tailwind CSS v4 (136 Vitest tests)
│   └── docker/               # Nginx reverse-proxy config for production container
├── docs/                     # Database schema, specs, Docker & model guides, screenshots, devlog
├── .github/workflows/ci.yml  # GitHub Actions CI pipeline
└── docker-compose.yml        # 4-service stack (postgres, backend, worker, frontend)
```

## Known Limitations

- **Large legal acts on free LLM tiers:** Very large acts (e.g., an entire Labor Code) take longer under free-tier RPM/RPD quotas, though chunked background processing and per-chunk retry allow completing extraction incrementally.
- **Textual rule accuracy:** Textual (non-structured) rules rely on LLM judgment; on the labeled evaluation corpus, precision and recall for textual rules reached `0.83`. Open improvements are tracked in [`docs/TODO.md`](docs/TODO.md).
- **Planned extensions:** Semantic auditing, fact extraction, document builder, digital signatures (EDS), and commented PDF/DOCX export are tracked in [`docs/DIPLOMA.md`](docs/DIPLOMA.md).

## Documentation & License

- [Русская документация (README.ru.md)](README.ru.md)
- [Backend Architecture & API Reference](backend/README.md)
- [Frontend Architecture & Conventions](frontend/README.md)
- [Evaluation Corpus & Metrics](backend/evaluation/README.md)
- [Database Schema — 24 Tables & ER Diagrams (RU)](docs/DATABASE.md)
- [Docker Deployment & Migration Guide (RU)](docs/docker.md)
- [Model Presets & Rate Limits (RU)](docs/model-configuration.md)
- [API Debugging Guide (RU)](docs/DEBUG.md)
- [Technical Specification (RU)](docs/TASK.md)
- [Development Log (RU)](docs/DEVLOG.md)
- [Open Tasks (RU)](docs/TODO.md) & [Diploma Roadmap (RU)](docs/DIPLOMA.md)
- Released under the [MIT License](LICENSE).
