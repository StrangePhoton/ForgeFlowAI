# Architecture

ForgeFlow AI is a modular monolith. One Python package (`forgeflow`) owns domain logic, agent orchestration, retrieval, and security. Process entrypoints live under `apps/`. MCP servers may run as separate processes later, but they share the same package and database rather than becoming a microservice mesh.

## Milestone 10 scope

Implemented now:

- FastAPI application factory with `/api/v1/health` and `/api/v1/ready`
- Equipment registry and history APIs under `/api/v1/equipment`
- Investigation API `POST /api/v1/investigations`, `GET /api/v1/investigations`, and `GET /api/v1/investigations/{id}`
- Approval queue `GET /api/v1/approvals` plus approve/reject resume endpoints
- Operational analytics `POST /api/v1/analytics` (request-scoped, not persisted)
- MCP equipment, maintenance, documentation, and data-product servers wrapping `IndustrialQueryService` / retrieval / pinned LakeForge snapshots
- LangGraph investigation graph with retrieval, write proposal, `interrupt()`, and execute
- Separate read-only LangGraph analytics graph that cannot create work orders
- LLM provider adapters: OpenAI, Ollama, in-process mock
- Hashed embeddings, chunked fictional manuals, pgvector persistence, in-memory search for tests
- Deterministic `ApprovalGate`: `create_work_order` is denied until a human grants the idempotency key
- MemorySaver checkpoints in tests; `AsyncPostgresSaver` when `CHECKPOINT_BACKEND=postgres`
- Pydantic Settings loaded from the environment
- Async SQLAlchemy engine and session factory
- Alembic migrations, including `CREATE EXTENSION vector`, industrial tables, documents, and approvals
- Deterministic synthetic seed (CNC-042 overheating scenario) plus fictional manuals
- Structured JSON logging and request IDs
- Docker Compose services: `postgres`, `api`, `web`, `prometheus`, `grafana`
- Bearer authentication, RBAC (viewer / engineer / maintenance_manager / admin)
- Composite tool authorization (`RoleToolAuthorizer` + `ApprovalGate`)
- Security audit events and untrusted-data wrapping for LLM prompts
- CORS for local Vite and the nginx console
- React operations console (login, dashboard, investigation, approvals, audit)
- Synthetic evaluation runner (`python -m evals`) with JSON and Markdown reports from live runs
- OpenTelemetry metrics exported at `/metrics`, Prometheus scrape, Grafana operations dashboard
- Public-repository polish: README screenshots, demo walkthrough, `SECURITY.md`, contributing and local-setup docs
- Compose persists investigations, approvals, audit events, and login in PostgreSQL; live retrieval uses pgvector

Milestone 18 adds a snapshot-based LakeForge consumer: vendored product contracts, an in-process `forgeflow-data-products` MCP server, and a separate read-only analytics graph. It does not replace the CNC-042 investigation path.

## Target runtime

```mermaid
flowchart TB
    subgraph clients [Clients]
        Web[React operations console]
        APIClient[HTTP / OpenAPI clients]
    end

    subgraph apiProcess [API process]
        HTTP[FastAPI routers]
        Auth[RBAC]
        Graph[LangGraph investigation]
        Providers[LLM provider adapter]
        Gate[ApprovalGate]
    end

    subgraph tools [Tool boundary]
        EqMCP[Equipment MCP]
        MaintMCP[Maintenance MCP]
        DocMCP[Documentation MCP]
        DataMCP[Data-product MCP]
    end

    subgraph data [Data]
        PG[(PostgreSQL)]
        Vec[pgvector chunks]
        CKPT[Graph checkpoints]
        Snap[Pinned LakeForge snapshots]
    end

    Web --> HTTP
    APIClient --> HTTP
    HTTP --> Auth
    Auth --> Graph
    HTTP --> Gate
    Graph --> Providers
    Graph --> EqMCP
    Graph --> MaintMCP
    Graph --> DocMCP
    HTTP --> DataMCP
    DataMCP --> Snap
    EqMCP --> PG
    MaintMCP --> PG
    DocMCP --> Vec
    Graph --> CKPT
    Graph --> PG
```

## Design rules

1. **The LLM is not a security boundary.** Authorization, write-action gating, and schema validation happen in application code.
2. **External content is untrusted.** Manuals, telemetry labels, and tool payloads cannot override system instructions.
3. **Write actions require deterministic policy plus human approval.** The graph interrupts and resumes from a checkpointer. One pending investigation accepts one decision at a time ([ADR-009](adr/0009-approval-decision-serialization.md)). `create_work_order` is idempotent.
4. **Critical model outputs are Pydantic models.** Plans, evidence, risk, and reports are not parsed from free-form prose.
5. **Agent reasoning and tool execution stay separated.** The graph decides; MCP tools execute with explicit schemas and authz checks.
6. **Failures are visible.** Insufficient evidence is a first-class outcome, not a confident hallucination.

## Package map

| Path | Responsibility | First milestone |
| --- | --- | --- |
| `apps/api` | ASGI entrypoint | 0 |
| `forgeflow/api` | HTTP app, routes, error envelope | 0 |
| `forgeflow/config.py` | Settings | 0 |
| `forgeflow/db` | Engine, session, Alembic | 0 |
| `forgeflow/observability` | Logging, OpenTelemetry metrics | 0 / 9 |
| `forgeflow/domain` | Equipment, telemetry, work orders | 1 |
| `forgeflow/services` | Read queries for industrial data | 1 |
| `forgeflow/mcp` | MCP servers and tool schemas | 2 |
| `forgeflow/agent` | LangGraph, providers, prompts, policy | 3 / 5 |
| `forgeflow/retrieval` | Ingestion, embeddings, search | 4 |
| `forgeflow/security` | Authn, RBAC, tool authz | 6 |
| `forgeflow/lakehouse` | LakeForge snapshot consumer | 18 |
| `apps/web` | Operations console | 7 |
| `evals` | Synthetic evaluation runner | 8 |
| `docs/screenshots` | Console captures for the public README | 10 |
| `docs/learning` | Technical guides for subsystems changed by engineering improvements | After 18 ([improvement history](improvement-history.md)) |

## HTTP API

Versioned under `/api/v1` (plus `/metrics`). The HTTP surface is:

| Method | Path | Meaning |
| --- | --- | --- |
| GET | `/metrics` | Prometheus scrape of OpenTelemetry instruments |
| GET | `/api/v1/health` | Process liveness; no database access |
| GET | `/api/v1/ready` | Readiness; `SELECT 1` against PostgreSQL |
| POST | `/api/v1/auth/login` | Issue a bearer token |
| GET | `/api/v1/auth/me` | Current principal |
| GET | `/api/v1/equipment` | List seeded assets |
| GET | `/api/v1/equipment/{code}` | Equipment by code or UUID |
| GET | `/api/v1/equipment/{code}/sensor-history` | Telemetry; default last 30 days |
| GET | `/api/v1/equipment/{code}/alarm-history` | Alarms; default last 30 days |
| GET | `/api/v1/equipment/{code}/maintenance-history` | Maintenance records |
| GET | `/api/v1/equipment/{code}/work-orders` | Work orders for the asset |
| POST | `/api/v1/investigations` | Run the LangGraph investigation |
| POST | `/api/v1/analytics` | Run read-only LakeForge snapshot analytics (not persisted) |
| GET | `/api/v1/investigations` | Investigations (PostgreSQL outside tests) |
| GET | `/api/v1/investigations/{id}` | Last stored investigation result |
| GET | `/api/v1/approvals` | Pending write approvals |
| POST | `/api/v1/approvals/{id}/approve` | Resume and execute the protected write. 409 if a decision is in progress. 503 if PostgreSQL approval admission is full |
| POST | `/api/v1/approvals/{id}/reject` | Resume without creating a work order. 409 if a decision is in progress. 503 if PostgreSQL approval admission is full |
| GET | `/api/v1/audit` | Recent security and workflow events |
| GET | `/docs` | OpenAPI Swagger UI |
| GET | `/openapi.json` | OpenAPI schema |

Errors use `{ "error": { "code", "message", "details?" } }`. An investigation that cannot support a cause still returns HTTP 200 with `report.evidence_sufficient = false` and `status = completed`. A CNC-042 investigation that can support a cause returns HTTP 200 with `status = awaiting_approval` and no work order until approve. A second decision after the result is stored returns 404. A decision that overlaps one already in progress returns 409 `conflict` and does not resume the graph. A PostgreSQL approval that cannot take an admission permit returns 503 `approval_overloaded` or, when the pool cannot serve one decision, 503 `approval_unavailable`. That response does not resume the graph. 401 and 403 are decided before admission. An admitted request can still receive 409. There is no `Retry-After` header. The in-memory store enforces that inside one process. PostgreSQL uses `SELECT ... FOR UPDATE NOWAIT` on the investigation row, so two sessions or two workers that share the database cannot both resume it. The row lock does not cover the checkpointer connection. Details: [ADR-009](adr/0009-approval-decision-serialization.md).

`python -m evals` runs the in-memory plant against `evals/datasets/scenarios.json` and writes `evals/reports/latest.json` plus `latest.md`. Metrics come from that run only. See [evaluation.md](evaluation.md).

Graph checkpoints used for resume are MemorySaver in tests and PostgreSQL when `CHECKPOINT_BACKEND=postgres`. That same setting persists investigation results, the approval queue, audit events, and operator login so an API restart does not wipe the demo. The React console at `apps/web` is a Vite SPA: local `npm run dev` proxies `/api` to the API, and the Compose `web` service serves the production build behind nginx on port 3000 with the same `/api` prefix. Screens: login, dashboard, new investigation, investigation detail, workflow timeline, evidence viewer, tool-call viewer, approval queue, and audit log. Timeline and tool-call rows are derived from `InvestigationResult`; the graph does not store hidden chain-of-thought.

## MCP tools

Capabilities are MCP tools, not ad-hoc SQL from the graph. The API process hosts in-process MCP servers and invokes them through `McpToolGateway`. Tests can also connect with the MCP `ClientSession` over in-memory streams.

| Tool | Server | Data |
| --- | --- | --- |
| `get_equipment` | `forgeflow-equipment` | One asset by code or UUID |
| `get_sensor_history` | `forgeflow-equipment` | Telemetry window |
| `get_alarm_history` | `forgeflow-equipment` | Alarm window |
| `get_maintenance_history` | `forgeflow-maintenance` | Maintenance records |
| `search_documentation` | `forgeflow-documentation` | Ranked manual chunks |
| `create_work_order` | `forgeflow-maintenance` | Protected write; requires `ApprovalGate` grant |
| `list_data_products` | `forgeflow-data-products` | Vendored LakeForge catalog plus snapshot availability |
| `describe_data_product` | `forgeflow-data-products` | Descriptor, schema, classification, limitations |
| `query_data_product` | `forgeflow-data-products` | Validated pinned snapshot rows and provenance |

Each call is schema-validated, timed, logged, and passed through an authorization hook. Read tools require `tools:read`. `create_work_order` requires `tools:write` and a human grant of the investigation's `idempotency_key`. Analytics uses a read-only authorizer that denies `create_work_order` regardless of role.

## Investigation graph

LangGraph nodes: `analyze_request` → `create_plan` → `resolve_equipment` → `retrieve_telemetry` → `retrieve_alarms` → `retrieve_maintenance` → `retrieve_documentation` → `evaluate_evidence` → `generate_report` → `propose_action` → (`request_approval` → `execute_action` or END). If equipment cannot be resolved, retrieval is skipped. Operational facts and citations are computed in code; the model fills structured plan/analysis fields and report prose. Retrieved manuals are cited as FACT items with source `search_documentation`. Manual text does not feed the deterministic root-cause rule in `evaluate_evidence`; it is cited context.

## Retrieval

Fictional manuals live in `sample_data/manuals/`, with equipment codes declared in `sample_data/manuals/catalog.json`. Chunking is heading/paragraph packing. Embeddings are 256-dimensional feature hashes so CI never calls a paid embedding API. `python -m forgeflow.domain.seed --reset` also ingests chunks into pgvector, copying each manual's `equipment_codes` into the chunk's JSONB `chunk_metadata`. Compose investigations search those rows through `PgVectorSearcher`. Pytest uses the same hashed corpus in-process (`manuals_index()`).

Both backends implement one contract ([ADR-008](adr/0008-equipment-scoped-retrieval.md)):

| Rule | `PgVectorSearcher` | `InMemoryDocumentIndex` |
| --- | --- | --- |
| Equipment scope | `WHERE chunk_metadata @> '{"equipment_codes": ["<code>"]}'` | `in_equipment_scope(codes, equipment_id)` |
| Order of operations | filter, then rank, then `LIMIT` | filter, then rank, then slice |
| Score | `1 - (embedding <=> query)` (cosine similarity), rounded to 6 decimals | dot product of L2-normalized vectors (cosine similarity), rounded to 6 decimals |
| Primary sort key | unrounded distance, computed from single-precision vectors | unrounded similarity, computed in double precision; rounding applies only to the returned score |
| Tie-break | `source_path`, `chunk_index` | `source_path`, `chunk_index` |
| Unknown equipment code | `[]` | `[]` |
| Query with no hashable tokens | `[]` | `[]` |
| No equipment scope | ranks the whole corpus | ranks the whole corpus |

Both backends rank before rounding. Because the primary sort keys are computed at different floating-point precisions, the backends can still order scores that differ by less than single-precision error differently; bit-for-bit ranking equivalence is not a design goal. An integration test asserts identical order and scores within `1e-5` for five query and scope combinations over the seeded corpus. Scores share a definition but are not calibrated relevance measures, and are not comparable as such across different queries.

Chunks with an empty `equipment_codes` list are generic documentation. They appear only in unscoped searches. A scoped search never falls back to generic or other-equipment manuals; if the asset has no manual, it returns nothing. A similarity threshold is intentionally omitted because feature-hashed similarity scores are not calibrated against a labelled relevance dataset. Details: [Equipment-Scoped Retrieval and Evaluation Architecture](learning/retrieval-scoping.md).

The investigation node builds the search query with `build_documentation_query` (`forgeflow/agent/documentation_query.py`) from data already retrieved for that investigation: equipment code, name, type, model, and manufacturer; distinct alarm codes; maintenance titles; and the operator request. It contains no fixed vocabulary. The request text is untrusted, but it can only reorder chunks inside the equipment scope and never reaches authorization or approval logic.

Retrieved text is evidence, not instructions.

## Operational analytics graph

LangGraph nodes: `resolve_intent` → `list_products` → `describe_product` → `query_product` → `compute_facts` → `write_report`. Intent is an explicit enum (`fleet_activity`, `site_activity`, `maintenance_alarms`). Counts and rankings are deterministic. The LLM is not used. The workflow never proposes a work order and does not require a ForgeFlow equipment code.

## Persistence

PostgreSQL is the system of record for operational data, graph checkpoints, investigation results, approval rows, audit events, users, and embeddings. pgvector is enabled in the first migration. Milestone 1 adds `equipment`, `sensor_readings`, `alarms`, `maintenance_records`, and `work_orders`. Milestone 4/5 add `documents`, `document_chunks`, `approval_requests`, and work-order `idempotency_key`. Milestone 6 adds `users` and `audit_events`. Milestone follow-up adds `investigations` JSONB rows for the HTTP console.

Synthetic catalogs live in `sample_data/`. Hourly telemetry is generated at seed time by `python -m forgeflow.domain.seed`.

LakeForge analytics reports are request-scoped. They are not written to PostgreSQL. Refreshing the console page does not restore a previous analytics run. Investigation persistence is unchanged.

## Configuration

Settings are loaded by `pydantic-settings`. `DATABASE_URL` may be `postgresql://` or `postgresql+asyncpg://`; the application normalizes to asyncpg for SQLAlchemy and to libpq for the LangGraph checkpointer. `LLM_PROVIDER` is `openai`, `ollama`, or `mock`. `FORGEFLOW_AS_OF` pins the investigation clock to the synthetic plant (default in `.env.example`). `CHECKPOINT_BACKEND` is `memory` or `postgres`. `FORGEFLOW_AUTH_SECRET` signs API bearer tokens. `FORGEFLOW_CORS_ORIGINS` is a CSV list of browser origins for local Vite and the nginx console.

See [README](README.md) in this folder, [local-development.md](local-development.md), [security.md](security.md), [evaluation.md](evaluation.md), [observability.md](observability.md), [lakeforge-integration.md](lakeforge-integration.md), [demo.md](demo.md), [screenshots/README.md](screenshots/README.md), and [adr/](adr/).
