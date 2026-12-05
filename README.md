# ForgeFlow AI

An engineer files an operational request. The system plans an investigation, pulls equipment telemetry, alarms, maintenance history, and manual sections through MCP tools, then **stops for a human** before it can create a work order. The model never decides whether a write is allowed.

This is a **lab you can clone**, not a hosted product. The plant is synthetic. The default LLM is an in-process mock. Embeddings are hashed so CI never calls a paid API. Compose still persists investigations, the approval queue, audit events, and logins in PostgreSQL, so restarting the API does not wipe the demo.

```bash
git clone <repository-url>
cd forgeflow-ai
cp .env.example .env
docker compose up --build
docker compose exec api python -m forgeflow.domain.seed --reset
```

Open [http://localhost:3000](http://localhost:3000). Sign in as `engineer` / `engineer-dev`, run `Investigate overheating on CNC-042`, then approve as `manager` / `manager-dev`.

## Demo

Engineer investigation → manager approval → work order, captured from the running console:

![ForgeFlow CNC-042 demo](docs/screenshots/demo.gif)

Still frames and how to recapture: [docs/screenshots/README.md](docs/screenshots/README.md). Script: [docs/demo.md](docs/demo.md).

## Console

| Sign in | Operations dashboard |
| --- | --- |
| ![Sign in](docs/screenshots/login.png) | ![Dashboard](docs/screenshots/dashboard.png) |

| CNC-042 investigation | Approval queue |
| --- | --- |
| ![Investigation](docs/screenshots/investigation.png) | ![Approvals](docs/screenshots/approvals.png) |

Also in the repo: [new investigation](docs/screenshots/new-investigation.png) and [audit log](docs/screenshots/audit.png).

## Problem

Industrial investigations mix noisy operational data, technical manuals, and write actions that must not run unchecked. A chatbot wrapper around an LLM cannot own that workflow: authorization, tool execution, evidence, approval, and audit have to be software systems, with the model used only where judgment is actually required.

## What works today

- FastAPI application with versioned health, readiness, auth, equipment history, investigation, approval, and audit endpoints
- PostgreSQL 16 with pgvector: industrial tables, ingested manuals, graph checkpoints, investigations, approvals, audit events, and demo users
- Deterministic synthetic seed for five fictional machines, including CNC-042, plus fictional manuals
- MCP tools `get_equipment`, `get_sensor_history`, `get_alarm_history`, `get_maintenance_history`, `search_documentation`, `create_work_order`, plus read-only LakeForge tools `list_data_products`, `describe_data_product`, and `query_data_product`
- LangGraph investigation: request → plan → retrieve operational data and manuals → evidence → report → propose write → interrupt → execute
- Separate read-only operational analytics workflow over pinned LakeForge snapshots (not a live query)
- Hashed embeddings (no paid embedding API) stored with pgvector; Compose investigations search those rows, tests use the same hashed corpus in-process
- Equipment-scoped documentation search: both backends filter by the resolved equipment code before ranking, report cosine similarity, and build the query from the investigation's own data
- Deterministic approval policy plus RBAC: `create_work_order` needs `tools:write` and a human grant of that investigation's idempotency key
- Bearer-token login with viewer / engineer / maintenance_manager / admin roles; retrieved text cannot skip those checks
- LLM provider abstraction for OpenAI, Ollama, and an in-process mock (tests and the Compose default never call a paid API)
- React operations console: login, dashboard, investigation, evidence, tool calls, approval queue, operational analytics, audit log
- Synthetic evaluation harness (`python -m evals`) with JSON and Markdown reports from actual runs; retrieval precision and prohibited-manual checks determine scenario pass/fail
- OpenTelemetry metrics for HTTP, agent runs, tools, retrieval, LLM calls, and approvals; Prometheus scrape at `/metrics`
- Docker Compose Prometheus (9090) and Grafana (3001) with a ForgeFlow operations dashboard
- pytest, ruff, mypy, Vitest, and a GitHub Actions workflow

See [docs/architecture.md](docs/architecture.md), [docs/security.md](docs/security.md), [docs/evaluation.md](docs/evaluation.md), [docs/observability.md](docs/observability.md), [docs/local-development.md](docs/local-development.md), and [docs/lakeforge-integration.md](docs/lakeforge-integration.md).

## Architecture

```mermaid
flowchart LR
    User[Operator] --> Web[Web console]
    Web --> Auth[Bearer RBAC]
    Auth --> API[FastAPI]
    API --> Graph[LangGraph]
    Graph --> MCP[MCP tools]
    MCP --> DB[(PostgreSQL + pgvector)]
    Graph --> RAG[Retrieval]
    RAG --> DB
    Graph --> HITL[Approval queue]
    HITL --> User
    API --> Analytics[Read-only analytics graph]
    Analytics --> Snap[Pinned LakeForge JSON snapshots]
```

The LLM is not a security boundary. Authorization, schema validation, and write-action gating live in application code.

## Technology stack

| Area | Choice |
| --- | --- |
| API | Python 3.12+, FastAPI, Pydantic v2 |
| Data | PostgreSQL 16, pgvector, SQLAlchemy 2, Alembic |
| Tools | MCP (`mcp` SDK) wrapping industrial queries and retrieval |
| Agent | LangGraph explicit state graph with interrupt + checkpointer |
| LLM | OpenAI, Ollama, or in-process mock |
| Embeddings | Deterministic hashed vectors (256-d); no paid embedding API |
| Web | React 19, TypeScript, Vite, nginx |
| Observability | OpenTelemetry metrics, Prometheus, Grafana |
| Packaging | Docker Compose |
| Quality | pytest, ruff, mypy, Vitest, GitHub Actions |

## Quick start

Requirements: Docker Desktop (or another Compose-compatible Docker engine). No Ollama or OpenAI key is required for the default mock provider. After the commands at the top of this README, the console, API, Prometheus, and Grafana are on the ports below.

| URL | Service |
| --- | --- |
| [http://localhost:3000](http://localhost:3000) | Operations console |
| [http://localhost:8000/docs](http://localhost:8000/docs) | OpenAPI |
| [http://localhost:8000/metrics](http://localhost:8000/metrics) | Prometheus scrape |
| [http://localhost:9090](http://localhost:9090) | Prometheus UI |
| [http://localhost:3001](http://localhost:3001) | Grafana (anonymous viewer; admin/admin) |

API checks:

```bash
curl http://localhost:8000/api/v1/health
curl http://localhost:8000/api/v1/ready
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"engineer\",\"password\":\"engineer-dev\"}" | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
curl http://localhost:8000/api/v1/equipment/CNC-042 -H "Authorization: Bearer $TOKEN"
curl -X POST http://localhost:8000/api/v1/investigations \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d "{\"request\":\"Investigate overheating on CNC-042\"}"
```

A CNC-042 investigation returns `status: awaiting_approval` and cites the fictional cooling manual. Approve as `manager` / `manager-dev`:

```bash
MANAGER=$(curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"manager\",\"password\":\"manager-dev\"}" | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
curl http://localhost:8000/api/v1/approvals -H "Authorization: Bearer $MANAGER"
curl -X POST http://localhost:8000/api/v1/approvals/<investigation_id>/approve \
  -H "Content-Type: application/json" -H "Authorization: Bearer $MANAGER" \
  -d "{\"decision\":\"approve\"}"
```

Set `LLM_PROVIDER=ollama` or `openai` in `.env` if you want a real model. Tests always use the mock provider. Compose sets `CHECKPOINT_BACKEND=postgres`; the default test suite uses in-memory checkpoints.

Default local credentials in `.env.example` are for development only. See [SECURITY.md](SECURITY.md).

## LakeForge snapshots

Operational analytics reads committed `lakeforge query` JSON for `fleet.vehicle_activity`, `operations.site_activity`, and `maintenance.alarm_events`. Configure `LAKEFORGE_SNAPSHOT_DIR` and `LAKEFORGE_SNAPSHOT_RUN_ID`. This is snapshot integration, not streaming. Details: [docs/lakeforge-integration.md](docs/lakeforge-integration.md).

## Demo scenario

CNC-042 (ForgeMach FX-400) has a planted last-30-day pattern:

- rising temperature
- declining coolant flow
- nine `TEMP_HIGH` alarms
- overdue cooling-system inspection
- no open work order for cooling
- a fictional FX-400 coolant-loop manual that describes that failure mode

An investigation for CNC-042 should produce FACT / INFERENCE / RECOMMENDATION findings that cite those signals and the manual, then wait for approval before creating a work order. Peer assets (PUMP-AX200, CONVEYOR-B17, PRESS-HYD-03, COMPRESSOR-C09) do not share that pattern and do not propose a protected write.

Step-by-step recording script: [docs/demo.md](docs/demo.md).

## Engineering improvements

A December 2026 engineering audit produced a set of findings. Each is tracked with its status, measurements, and verification record in [docs/improvement-history.md](docs/improvement-history.md).

**Equipment-scoped retrieval and evaluation gates (FF-01, FF-07).** FF-07 is implemented and verified. FF-01 is implemented; verification of the HTTP-to-pgvector path and the Compose stack is outstanding.

- **Problem.** A CNC-042 investigation cited the conveyor-belt and pump-seal manuals as evidence. Documentation search boosted the matching equipment instead of filtering, so unrelated chunks filled the top five. The pgvector backend reported a constant score (1.0, or 1.2 for a match) instead of a similarity, and every asset was searched with CNC cooling vocabulary. The evaluation harness measured precision 0.5 for CNC-042 and still passed the scenario.
- **Impact.** Root-cause determination was not affected; it comes from deterministic telemetry, alarm, and maintenance rules. Operators, however, saw unrelated manuals presented as facts, and those manuals reached the LLM prompt that writes the report summary.
- **Change.**
  - Both search backends restrict results to the resolved equipment code before ranking and limiting. pgvector uses a JSONB `@>` predicate in `WHERE`.
  - Both report cosine similarity and return nothing for unknown codes.
  - The query is built from the equipment record, alarm codes, maintenance titles, and the request.
  - Evaluation scenarios can require a minimum retrieval precision and prohibit specific manuals.
- **Alternatives.** A similarity threshold, a stronger boost, post-filtering, hybrid search, a reranker, and a local embedding model were considered and not adopted: the defect was caused by scope rather than embedding quality, and feature-hashed scores are not calibrated. See [ADR-008](docs/adr/0008-equipment-scoped-retrieval.md).
- **Trade-offs.** An asset without a manual receives no documentation citations. Generic, untagged documents appear only in unscoped search. There is no relevance threshold, and scope does not guarantee that a cited chunk is semantically relevant.
- **Verification.** Unit and pgvector integration tests cover scope, backend parity for five query and scope combinations, and the evaluation gates, including a replay of the original defect. With the mock provider, `python -m evals` reports retrieval precision 1.0 for CNC-042 and PUMP-AX200 on the four-chunk synthetic corpus. The command returns exit code 1 when any scenario fails, after writing its reports, so the CI evaluation step enforces scenario outcomes ([details](docs/evaluation.md#exit-codes)).

Technical description: [Equipment-Scoped Retrieval and Evaluation Architecture](docs/learning/retrieval-scoping.md).

**Serialized approval decisions (FF-02).** Implemented. Verification of the PostgreSQL row-lock path is outstanding.

- **Problem.** Overlapping approve and reject requests could both observe `awaiting_approval` and both resume the graph. The work-order idempotency key collapsed duplicate work orders and did not keep the stored status or the audit events on one decision.
- **Change.** The handler takes an exclusive lease before resume. The in-memory store uses a process-local claim set. PostgreSQL locks the investigation row with `FOR UPDATE NOWAIT` until the decision is stored or released. The loser receives HTTP 409 and does not resume. A decision that is already stored still returns HTTP 404. If resume fails before the graph commits a decision, the lease is released and a retry is allowed. If the graph or a work order has already committed, that outcome is stored and a conflicting retry is not accepted.
- **Limits.** In-memory claims are not visible to a second process. The row lock does not cover the checkpointer connection. This is not exactly-once execution. Maker-checker policy (FF-03) and approval-queue schema work (FF-04) are unchanged. See [ADR-009](docs/adr/0009-approval-decision-serialization.md).

Technical description: [Approval Concurrency and Transaction Safety](docs/learning/approval-concurrency-and-transaction-safety.md).

## Known limitations and roadmap

Current limitations:

- The plant, manuals, and LakeForge snapshots are synthetic. The default LLM provider is an in-process mock, so the evaluation suite is a deterministic regression suite, not an assessment of model quality.
- Retrieval uses 256-dimensional feature-hashed embeddings over three manuals. It provides exact equipment scoping, not semantic search quality.
- LakeForge integration reads pinned snapshot files; there is no live query path.
- Authentication uses demo accounts and HMAC bearer tokens. It is not a production identity provider, and `/metrics` is unauthenticated. See [SECURITY.md](SECURITY.md).

Planned improvements from the audit include approver integrity (FF-03, FF-04), drift detection for vendored LakeForge contracts (XR-01), runtime and security hardening (FF-05, FF-06), and reproducible dependency builds (FF-09). FF-02 is implemented, with PostgreSQL verification outstanding. Status and scope: [docs/improvement-history.md](docs/improvement-history.md).

## Local checks (without Docker)

Python 3.12+ is required. On Windows, create a venv and install extras:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
ruff check forgeflow apps tests evals
ruff format --check forgeflow apps tests evals
mypy forgeflow apps evals
pytest
python -m evals
cd apps/web
npm ci
npm run lint
npm test
npm run build
```

Integration tests skip automatically when PostgreSQL is not reachable. On Windows with PostgreSQL reachable, the two tests in `tests/integration/test_workflow_persistence.py` fail because psycopg's async mode cannot use the default `ProactorEventLoop`; CI runs on Ubuntu. Against a migrated database:

```powershell
alembic upgrade head
python -m forgeflow.domain.seed --reset
pytest -m integration
```

## Contributing and license

- [CONTRIBUTING.md](CONTRIBUTING.md)
- [SECURITY.md](SECURITY.md)
- MIT. See [LICENSE](LICENSE).
