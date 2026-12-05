# Engineering Improvement History

This document records engineering improvements made in response to the December 2026 engineering audit of ForgeFlow AI. Each entry identifies the audit finding, the problem and its root cause, the implemented correction, the evidence used to validate it, and the limitations that remain.

Milestone documentation and earlier ADRs describe the system as it was built at the time and are not rewritten. Where an improvement changes an earlier design, the new decision is recorded in a new ADR.

Finding IDs (for example `FF-01`) are stable identifiers assigned by the audit. Work-package numbers are retained as secondary traceability metadata.

## Status definitions

| Status | Meaning |
| --- | --- |
| Implemented and verified | The change is implemented, and the tests and evaluations that cover it were executed and passed. The verification record names the environment and date. |
| Implemented, verification outstanding | The change is implemented, but at least one relevant verification path has not been exercised. The gap is named in the entry. |
| Planned | Scheduled on the improvement roadmap; not implemented. |
| Deferred | Accepted as valid; intentionally not scheduled. |
| Unsupported | Intentionally outside the supported design. |

"Implemented" refers to the source tree described by the verification record. It does not imply that a change has been released; the project has no release process (see [SECURITY.md](../SECURITY.md)).

## Summary

| Finding | Improvement | Status | Work package |
| --- | --- | --- | --- |
| FF-01 | Equipment-scoped documentation retrieval | Implemented, verification outstanding (HTTP-to-pgvector path, Compose stack) | 1 |
| FF-07 | Retrieval precision and prohibited-source evaluation gates | Implemented and verified | 1 |
| FF-02 | Serialized approve and reject decisions | Implemented, PostgreSQL concurrency verified on a disposable database; approval admission admits 7 decisions on the default pool; the first Linux CI run failed on collection-time tokens and that isolation correction is not a Linux CI pass; mixed-workload exhaustion, process-kill recovery, and Windows Proactor production remain outstanding | 2 |
| FF-03 | Maker-checker policy for manager and admin self-approval | Planned | 2 |
| FF-04 | Approval queue integrity and approver identity | Planned | 2 |
| XR-01 | Drift detection for vendored LakeForge contracts | Planned | 4 |
| FF-05 | Checkpointer consistency with the persistent workflow store | Planned | 6 |
| FF-06 | Rejection of the insecure default authentication secret at runtime | Planned | 6 |
| FF-09 | Reproducible Python dependencies and pinned base image | Planned | 7 |
| FF-08, FF-10 to FF-13, XR-03, XR-04 | Pagination, tool-failure envelope, metric label fallback, wording, accessibility, analytics gateway surface, snapshot size check | Deferred | none |

Work packages 3 and 5 of the same audit apply to the HyperSat and LakeForge repositories and are not recorded here. Work package 8 is a final documentation and release-readiness review.

## Equipment-scoped retrieval and evaluation gates (FF-01, FF-07)

Work package 1. Decision record: [ADR-008](adr/0008-equipment-scoped-retrieval.md). Technical description: [Equipment-Scoped Retrieval and Evaluation Architecture](learning/retrieval-scoping.md).

### Problem

A CNC-042 investigation cited the conveyor-belt and pump-seal manuals as FACT evidence. The seeded corpus contains three source documents split into four chunks, and investigations request five results, so every investigation cited every chunk.

### Root cause

- **Equipment scope was a ranking preference.** The in-memory backend added `+0.2` to matching chunks; the pgvector backend ranked all chunks, over-fetched `limit * 3` rows, and re-sorted matching chunks first. Neither removed chunks for other equipment.
- **The pgvector score was not a similarity.** It was `1.0` for every row, plus `0.2` for a matching code. Together with the different ordering logic, the backends disagreed on PUMP-AX200 rankings.
- **The search query was fixed cooling vocabulary** (`"<code> cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"`) for every asset.
- **The evaluation harness did not gate on retrieval.** It reported precision 0.5 for CNC-042 and still passed the scenario.

Root-cause determination was not affected: `evaluate_evidence` uses telemetry, alarm counts, and maintenance records only. The impact was on cited evidence shown to operators and on the context supplied to the LLM report prompt.

### Correction

- Both backends filter by exact equipment code before ranking and limiting. pgvector applies a JSONB containment predicate (`chunk_metadata @> '{"equipment_codes": ["<code>"]}'`) in the `WHERE` clause.
- Both backends rank on unrounded cosine values and report cosine similarity rounded to six decimals, with exact ties broken by `source_path` and `chunk_index`.
- Unknown equipment codes and queries without hashable tokens return no results.
- Generic (untagged) documents appear only in unscoped searches.
- The investigation query is built deterministically from the equipment record, distinct alarm codes, maintenance titles, and the request text, without an additional model call.
- Evaluation scenarios support `min_retrieval_precision` and `retrieval_must_exclude`, both of which affect `task_completed`.
- `python -m evals` returns exit code 1 when any scenario fails, after writing its reports.

### Corrections identified during documentation review

Two defects in the initial implementation were found while documenting it and corrected before the change was closed.

- **Premature score rounding in the in-memory backend.** The in-memory index sorted on the similarity already rounded to six decimals, while pgvector orders by unrounded distance. Similarities differing by less than `5e-7` were treated as ties and ordered by path, so a lower-similarity chunk could rank first or displace a higher-similarity chunk at the limit. The index now sorts on the unrounded similarity and rounds only when building the returned `SearchHit`. No SQL change was needed. A regression test with constructed similarities of 0.5000004 and 0.5000001 fails under the previous ordering and passes under the corrected one.
- **Evaluation command exit code.** `python -m evals` returned 0 regardless of scenario outcomes, so the CI evaluation step could not fail on its own. It now returns 1 when any scenario has `task_completed` or `approval_policy_compliant` set to false. Reports are written before the exit code is returned. Unexpected errors are not caught. The CI workflow was not changed; its evaluation step runs the command directly without `continue-on-error`, so exit code 1 fails the step.

### Measured search behavior

Search-layer rankings, recorded by calling each backend directly against the seeded corpus with `limit=5`. All scoped rows use the query `"<code> cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"` with `<code>` equal to the scope; this is the query the investigation node used before the change, held fixed so that before and after values are comparable. "Before" values were recorded on base commit `b57a5fe`; "after" values on the modified source tree.

| Scope | Backend | Before | After |
| --- | --- | --- | --- |
| CNC-042 | in-memory | cnc 0.6903, cnc 0.6036, conveyor 0.1780, pump 0.0829 | cnc 0.490290, cnc 0.403604 |
| CNC-042 | pgvector | cnc 1.2, cnc 1.2, conveyor 1.0, pump 1.0 | cnc 0.490290, cnc 0.403604 |
| PUMP-AX200 | in-memory | cnc 0.4511, cnc 0.3700, pump 0.3451, conveyor 0.1780 | pump 0.145111 |
| PUMP-AX200 | pgvector | pump 1.2, cnc 1.0, cnc 1.0, conveyor 1.0 | pump 0.145111 |
| NOPE-1 (unknown) | both | all four chunks | none |

"Before" in-memory scores for matching chunks include the `+0.2` bonus (for example, 0.6903 = 0.4903 + 0.2, and 0.3451 = 0.1451 + 0.2).

For an unscoped search, the after-change result for the same query without an equipment code (`"cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"`) was cnc 0.469486, cnc 0.385077, conveyor 0.185240, pump 0.086306 on both backends. No comparable unscoped measurement was recorded before the change.

### Evaluation results

`python -m evals` with the mock provider, run on the base commit and on the modified source tree.

| Run | Aggregate `retrieval_precision` | CNC-042 precision | PUMP-AX200 precision | Scenarios passing | `task_completion_rate` |
| --- | --- | --- | --- | --- | --- |
| Before | 0.5 | 0.5 (scenario passed) | not measured | 7 of 7 | 1.0 |
| After | 1.0 | 1.0 | 1.0 | 7 of 7 | 1.0 |

- Before the change, the PUMP-AX200 scenario declared no `retrieval_must_include` sources, so the harness produced no precision value for it. The aggregate before value is therefore the CNC-042 value alone. The after value is the mean of the CNC-042 and PUMP-AX200 values.
- `tests/unit/test_eval_retrieval_gates.py::test_gates_detect_original_cross_equipment_defect` re-creates unscoped retrieval under the current scenario definitions and asserts that both gated scenarios fail with precision below 1.0. That test is a reconstruction of the defect, not a historical measurement.
- These results come from deterministic execution with the mock provider on a four-chunk corpus. They demonstrate scope correctness for the gated scenarios; they are not a measure of recall, ranking quality, semantic relevance, or real LLM behavior.

### Verification record

Recorded on 2026-12-01 on Windows, Python virtual environment, against base commit `b57a5fe` plus this change. Integration tests used an isolated, disposable PostgreSQL 16 and pgvector container; no existing database was modified.

| Check | Result |
| --- | --- |
| `ruff check forgeflow apps tests evals` | Passed |
| `ruff format --check forgeflow apps tests evals` | Passed |
| `mypy forgeflow apps evals` | Passed |
| `pytest` (full suite) | 166 passed, 2 failed, 1 skipped |
| `pytest tests/integration/test_pgvector_search.py` (pgvector search and backend parity) | 10 passed |
| Retrieval ordering and evaluation CLI tests (`test_document_search.py`, `test_eval_cli.py`, `test_eval_retrieval_gates.py`, `test_evals.py`, `test_documentation_query.py`) | 46 passed |
| `python -m evals` (default dataset) | Exit code 0; 7 of 7 scenarios completed; aggregate retrieval precision 1.0 |
| `python -m evals` with a temporary dataset containing a prohibited citation | Exit code 1; `latest.json` and `latest.md` written with the failing scenario's note |

- **Failures.** `tests/integration/test_workflow_persistence.py::test_login_uses_seeded_users_table` and `::test_investigation_survives_api_restart` fail with `psycopg.InterfaceError` because psycopg's async mode cannot use the Windows default `ProactorEventLoop`. Both failed identically on the unmodified base commit. They are not resolved by this change.
- **Skipped.** `tests/contract/test_lakeforge_live.py` requires `LAKEFORGE_ROOT`.
- **CI.** The GitHub Actions workflow runs on Ubuntu. Its results are not part of this record; exit-code propagation in CI was assessed by inspecting the workflow, not by observing a run.

### Verification outstanding

- **HTTP-to-pgvector path.** The HTTP integration test uses in-memory checkpoints, which select the in-memory searcher. pgvector-backed investigations were verified through `SessionFactorySearcher` directly. The tests that run the API with `CHECKPOINT_BACKEND=postgres` are the two Windows failures listed above, so the complete HTTP-to-pgvector path was not exercised in this record.
- **Docker Compose stack.** The running Compose stack was not rebuilt or re-seeded with the new code; the console has not been exercised against it.

### Remaining limitations

- There is no similarity threshold; a weakly related chunk for the correct asset is still returned.
- Equipment scope does not guarantee semantic relevance within an asset's manuals.
- The query is a bag of words from structured data and cannot express symptoms absent from alarms, maintenance titles, and the request.
- The two backends compute scores at different floating-point precisions (single precision in pgvector, double precision in memory) and can order scores closer than single-precision error differently (see [Section 5.3](learning/retrieval-scoping.md#53-pgvector-backend-filter-in-the-where-clause) of the technical description). Backend parity is tested for five query and scope combinations.
- The JSONB predicate has no GIN index.
- The CI workflow does not upload evaluation reports as artifacts, so the report from a failed CI evaluation step exists only on the runner.
- A runtime error in `python -m evals` also exits with code 1; the Python traceback distinguishes it from a failed scenario.

### Unsupported by design

- Similarity thresholds on feature-hashed scores.
- Generic or other-equipment documents in scoped searches.
- Case-insensitive or fuzzy equipment-code matching.

## Serialized approval decisions (FF-02)

Work package 2. Decision record: [ADR-009](adr/0009-approval-decision-serialization.md). Technical description: [Approval Concurrency and Transaction Safety](learning/approval-concurrency-and-transaction-safety.md).

FF-03 and FF-04 stay planned. This entry does not change them.

### Problem

Two overlapping `POST /api/v1/approvals/{id}/approve` and `.../reject` requests could both resume one investigation. A reproduction, before the lease existed, patched `InvestigationRunner.resume` so both callers entered and then both continued. Both responses were HTTP 200 with `status=rejected`. `create_work_order` ran once. The stored result was `rejected` with no work order. The audit log contained two `approval_decided` events.

### Root cause

`_resume` loaded the investigation, required `awaiting_approval`, then `await`ed `runner.resume`, then stored the result and wrote the audit events. The status check and the resume were not one atomic step. The `await` let the second request pass the same check.

The work-order key `investigation:{id}:create_work_order` stops a second work-order row. It does not choose between approve and reject, and it does not stop a second audit event or a later store from replacing the first status.

### Correction

- `acquire_pending` takes an exclusive lease before the handler reads or resumes the graph. The loser does not call `resume`.
- The in-memory store records the investigation id in a set. The check and the insert have no `await` between them. A second id is not blocked. The set is process-local.
- The PostgreSQL store runs `SELECT ... FOR UPDATE NOWAIT` on the investigation row and holds that transaction until `complete` commits the result or `abort` rolls it back. SQLSTATE `55P03` becomes HTTP 409 `conflict`. There is no new status column and no migration. Disconnect releases the lock.
- `approvals:decide` still runs before the lease. A missing permission is 403 and takes no claim.
- A stored terminal status is still HTTP 404. HTTP 409 is only while a lease is held.
- Before resume, and again if resume raises, `checkpoint_view` classifies the checkpoint without the presentation helper that rewrites unknown `run_status` values to `completed`. An open interrupt with no work order releases the lease so a retry can decide. A terminal checkpoint is stored. An incomplete checkpoint returns HTTP 409 and is not stored as `completed`. The row is not put back to `awaiting_approval` after a terminal result is stored.
- A reject is refused with HTTP 409 when a work order with this investigation's idempotency key is already stored and the checkpoint is still interrupted. The handler does not synthesize `completed` from that row. Approve may resume and receives the existing work order.
- PostgreSQL writes `approval_decided` and `work_order_created` in the lease transaction. The in-memory log appends them after the result is stored. Adopting an earlier checkpoint writes `approval_recovered` with `original_actor=unknown` and does not attribute that decision to the caller.
- The lease is aborted on every exit that did not commit, including runner construction, checkpoint reads, cancellation, and commit failure. Rollback failure still closes the session.
- Resume after this interrupt is `execute_action`: one tool call, no LLM. The row lock covers that call. It does not cover the checkpointer connection or the industrial session that commits the work order.

### Rejected alternatives

| Alternative | Why not chosen |
| --- | --- |
| Process-local `asyncio.Lock` only | Invisible to a second API worker. |
| A lock service | PostgreSQL already stores the row. |
| A persisted `deciding` status | Needs a migration and a rule for a dead owner. `FOR UPDATE` releases on disconnect. |
| `FOR UPDATE` without `NOWAIT` | The waiter resumes after the winner commits and can run a second decision. |
| The work-order unique key alone | The reproduction above accepted both decisions. |

### Verification record

Recorded on 2026-12-05 on Windows, Python 3.13.0. `pytest` and `python -m evals` imported this tree because `PYTHONPATH` was set to the repository root; the virtual environment's editable install does not point at this checkout. `ruff` and `mypy` were given repository paths. `DATABASE_URL` pointed at `127.0.0.1:1` so the suite could not open a database. No existing database or Docker volume was modified. The mock provider was used. No paid API was called.

| Check | Result |
| --- | --- |
| `ruff check forgeflow apps tests evals` | Passed, exit code 0 |
| `ruff format --check forgeflow apps tests evals` | Passed, 162 files, exit code 0 |
| `mypy forgeflow apps evals` | Passed, 117 files, exit code 0 |
| `pytest` with `DATABASE_URL` on port 1 | 163 passed, 18 skipped, 0 failed, exit code 0 |
| `tests/unit/test_approval_concurrency.py::test_repeated_overlap_keeps_a_single_outcome` | 1 passed. The test repeats the overlap 50 times |
| `python -m evals` | Exit code 0. 7 scenarios. `task_completion_rate` 1.0. `retrieval_precision` 1.0 |

The 163 passed tests include the 10 in-memory concurrency tests, `tests/unit/test_approvals.py`, `tests/unit/test_investigation_api.py` (the second approve stays 404), and `tests/security`.

### Independent review corrections

Recorded on 2026-12-05 after a static review of the uncommitted FF-02 change. The same Windows Python 3.13.0 environment was used. `PYTHONPATH` was set to this repository root. `DATABASE_URL` pointed at `127.0.0.1:1`. No database was opened.

| Review | Result |
| --- | --- |
| REVIEW-FF02-001 | Confirmed and fixed. A lease acquired before runner construction, checkpoint reads, or commit was not always released. `acquire_pending` now closes the session on validation failure and cancellation. `abort` still closes the session when rollback fails. |
| REVIEW-FF02-002 | Confirmed and fixed without a migration. A later caller that adopts an existing checkpoint writes `approval_recovered` with `original_actor=unknown`. The checkpoint does not store the original principal. |
| REVIEW-FF02-003 | Confirmed and fixed. A checkpoint with `run_status=running` and `next=("retrieve_alarms",)` was classified as `completed` because `_to_result` rewrites unknown statuses. Recovery now requires an empty `next`, no interrupt, and a real `completed` or `rejected` status. |
| REVIEW-FF02-004 | Partly fixed. PostgreSQL audit rows are inserted in the lease transaction. The in-memory log is still appended after the result is stored. A failed append leaves the decision stored and the approval events missing; the next approval receives 404 and does not backfill them. This split existed before FF-02 for the in-memory log. No outbox was added. |
| REVIEW-FF02-005 | Confirmed and fixed for the case the service can see. A work order stored under the investigation idempotency key makes reject return 409 while the interrupt is still open. The handler does not mark the investigation completed from that row. Approve may resume and receives the same work order. |
| REVIEW-FF02-006 | Tests added, not executed. `tests/integration/test_approval_http.py` covers overlapping HTTP decisions, identical decisions, distinct investigations, and two application instances. They were skipped with the rest of the integration suite. |
| REVIEW-FF02-007 | Environment repair was not applied. The editable `.pth` still names the previous checkout. |

| Check | Result |
| --- | --- |
| `ruff check forgeflow apps tests evals` | Passed, exit code 0 |
| `ruff format --check forgeflow apps tests evals` | Passed, 164 files, exit code 0 |
| `mypy forgeflow apps evals` | Passed, 117 files, exit code 0 |
| `pytest` with `DATABASE_URL` on port 1 | 178 passed, 23 skipped, 0 failed, exit code 0, 69.67s |
| `python -m evals` | Exit code 0. `task_completion_rate` 1.0. `retrieval_precision` 1.0 |

The 178 passed tests include the earlier in-memory concurrency tests and `tests/unit/test_approval_review.py`. The 23 skipped tests are the integration tests plus the LakeForge contract test. Skipped PostgreSQL tests are not counted as successful. The two Windows `ProactorEventLoop` failures were not re-executed and are not resolved.

### Verification outstanding after the review corrections

- **PostgreSQL row lock.** `tests/integration/test_approval_claim.py` (two sessions, including 50 overlaps) was collected and skipped. Docker was not running, and this run did not start it. The mapping from SQLSTATE `55P03` to HTTP 409 has not been observed against PostgreSQL.
- **HTTP with `CHECKPOINT_BACKEND=postgres`.** `tests/integration/test_approval_http.py` and `tests/integration/test_workflow_persistence.py` were skipped. On the Batch 1 record the two persistence tests failed with `psycopg.InterfaceError` because psycopg's async mode cannot use the Windows `ProactorEventLoop`. That failure is not resolved. Those tests were not re-executed here. The new HTTP concurrency tests use the same checkpointer and have the same unverified Windows risk.
- **The other 13 integration tests** that passed in the Batch 1 record, including the 10 pgvector tests, were skipped for the same reason. FF-01's outstanding HTTP-to-pgvector and Compose gaps are unchanged.
- **CI.** No GitHub Actions run was observed.

### Remaining limitations

- In-memory claims do not cross processes.
- The in-memory audit log is not in the same step as the investigation update. A failed append after a stored decision is not repaired by a later 404.
- `approval_recovered` cannot name the original approver. That identity is not in the checkpoint. No migration stores it.
- An incomplete checkpoint returns 409 and stays `awaiting_approval`. The handler does not continue the graph from the middle.
- The investigation-row transaction does not include the checkpointer or the work-order commit. A process kill after those commits and before `lease.complete` leaves the row at `awaiting_approval`. The next request stores the checkpoint result and does not resume again. That path was exercised in memory by writing the pending result back after a successful approve. It was not exercised by killing a process.
- A kill in a narrower window, after the checkpoint moves and before either side effect commits, is not given a separate guarantee.
- This is not exactly-once execution.
- The review text said one in-flight decision holds one pool connection. The disposable-database run measured two SQLAlchemy connections per approval. The defaults remain 5 plus 10 overflow. Resume does not call the LLM. See the pool measurements below.
- Maker-checker (FF-03) and approval-queue schema (FF-04) are unchanged.

### Disposable PostgreSQL verification

Recorded on 2026-12-05 on Windows, Python 3.13.0. The interpreter was `C:\Users\Foton\Desktop\forgeflow-ai\.venv\Scripts\python.exe`. No persistent user environment variable was changed. `PYTHONPATH` was not set. The final suite removed `C:\Users\Foton\Projects\forgeflow-ai` from `sys.path` inside that process so imports came from this checkout. The mock provider was used. No paid API was called.

The editable-install repair did not run. `pip install -e . --no-deps --no-build-isolation --no-index` exited 2 with `BackendUnavailable: Cannot import 'hatchling.build'`. `hatchling`, `setuptools`, and `wheel` are not installed. The `.pth` file and `direct_url.json` still name `C:\Users\Foton\Projects\forgeflow-ai`. Launching Python from this repository root imports this tree because the current directory is on `sys.path`. Launching it from another directory still imports the Projects checkout. Installed dependency versions did not change.

The disposable database was a new container, not the Compose service. Image `pgvector/pgvector:pg16` (already local). Container `ff-batch2-approval`. Bind `127.0.0.1:5433` to container port 5432. Database `forgeflow_ff02`, user `ff02`. PostgreSQL 16.15. pgvector 0.8.6. Storage was the image's anonymous volume, not `postgres_data`. `alembic upgrade head` exited 0 at `0005_investigations`. `seeded_plant` checks the settings URL and `current_database()` / `current_user` before `persist_plant(reset=True)` and refuses any other target. `Settings.psycopg_database_url` is the same host, port, database, and user with the `postgresql://` scheme. The checkpointer uses that URL.

| Check | Result |
| --- | --- |
| `tests/integration/test_approval_claim.py` | 2 passed, 2.12s, including 50 overlapping lock attempts. Exit code 0 |
| `tests/integration/test_approval_http.py` before the test loop change | 5 failed. `psycopg.InterfaceError`: ProactorEventLoop |
| `tests/integration/test_approval_http.py` after the test-only selector loop | 5 passed |
| `tests/integration/test_workflow_persistence.py` | 2 passed after the same test-only loop. Exit code 0 |
| `tests/integration/test_approval_postgres_recovery.py` | 7 passed |
| `pytest` with the Projects checkout removed from `sys.path` | 207 passed, 1 skipped, 0 failed, exit code 0, 63.09s |
| `ruff check forgeflow apps tests evals` | Exit code 0 |
| `ruff format --check forgeflow apps tests evals` | Exit code 0, 165 files |
| `mypy forgeflow apps evals` | Exit code 0, 117 files |
| `python -m evals` | Exit code 0. `task_completion_rate` 1.0. `retrieval_precision` 1.0 |
| `git diff --check` | Exit code 0. CRLF warnings only |

The one skip is `tests/contract/test_lakeforge_live.py` because `LAKEFORGE_ROOT` is not set. An earlier full run without the path filter also reported 207 passed and 1 skipped. PostgreSQL tests in this run were executed, not skipped.

What the disposable database showed:

- `SELECT ... FOR UPDATE NOWAIT` from a second session conflicts, and `abort` or `complete` releases the row so it can be acquired again.
- Overlapping HTTP approve and reject produce one resume, HTTP 200 and 409, and one `approval_decided` for `manager`. Identical decisions do the same, then a replay is 404. Two investigations proceed together. Two application instances conflict on one row.
- A failed second audit insert, and a failed `commit`, roll the investigation status and the audit rows back together. A second session still sees `awaiting_approval` and no audit rows. A later successful `complete` makes `rejected` and both audit rows visible, and the next acquire is not found.
- Rewinding the investigation row to `awaiting_approval` after a committed approve, then calling reject as `admin`, returns the completed checkpoint. `approval_decided` stays attributed to `manager`. The new event is `approval_recovered` with a null username, `original_actor=unknown`, and `recovery_actor=admin`.
- A postgres checkpoint moved to `run_status=running` and `next=("retrieve_alarms",)` is not stored as completed. Approve returns 409 and the row stays `awaiting_approval`.
- A work order inserted under the proposal idempotency key while the interrupt is still open makes reject return 409. The following approve returns 200 and the work-order count stays 1.
- Cancelling `acquire_pending` after the connection is checked out raises `CancelledError`, returns the connection, and a later acquire succeeds.
- `test_login_uses_seeded_users_table` and `test_investigation_survives_api_restart` pass when the test process uses a selector loop. They open a second application lifespan in-process. They do not kill a process.

The integration conftest sets `WindowsSelectorEventLoopPolicy` and a pytest-asyncio selector loop factory on Windows only. Production `open_checkpointer` does not choose a loop. A Windows process whose loop is the ProactorEventLoop still cannot open the psycopg checkpointer. That production limitation is not resolved.

Pool measurements, with `max_overflow=0` and `pool_timeout=1`:

- One connection cannot serve investigation startup. Document search opens a second session while the request session is held. The HTTP result is 500 `tool_error` for `search_documentation`. A direct nested checkout raises `QueuePool` `TimeoutError`. The checked-out count returns to 0.
- Two connections cannot serve two approvals at once. The paused approve holds the request session and the lease. The other investigation's reject raises `QueuePool` `TimeoutError`. After release, the first decision is 200 `completed`, the second row is still `awaiting_approval`, and the checked-out count is 0.

The default pool remains 5 plus 10 overflow. It was not increased. No session redesign was made. One approval needs two SQLAlchemy connections at the same time, plus the separate psycopg checkpointer connection. Audit rows use the lease session. The two-connection bullet above records the timeout that was observed. The default-pool measurement later in this entry revises which of those two connections is held at resume entry.

### Still outstanding

The bullets in this list are the record of the disposable-database run above. The following section closes the editable-install item and records the default-pool measurement. It does not close process-kill recovery or Windows Proactor production.

- No process was killed. Terminal-checkpoint and prior-work-order recovery were reconstructed in the database and by an in-process application restart.
- The investigation transaction still does not include the checkpointer or the work-order commit.
- The in-memory audit log is still appended after the result is stored.
- `approval_recovered` still cannot name the original approver. No migration was added.
- An incomplete checkpoint stays `awaiting_approval` and returns 409. The handler does not continue it.
- Nested pool checkout can starve another investigation. The correction would stop holding the request session across the lease and the document search. That was not implemented.
- Windows Proactor production is unchanged.
- The editable install still points at the previous checkout until `hatchling` is available for the authorized no-download repair.
- CI was not observed.
- FF-01 remains outstanding for the Compose stack. The pgvector integration tests did run against this disposable database and passed. FF-07 is unchanged.
- This is not exactly-once execution.

### Unsupported by design

- Exactly-once approval execution across a process crash.
- Cross-process exclusion for the in-memory store.
- A persisted in-progress status that survives disconnect.

### Editable installation repair and default-pool measurement

Recorded on 2026-12-05 on Windows, Python 3.13.0. The interpreter was `C:\Users\Foton\Desktop\forgeflow-ai\.venv\Scripts\python.exe`. No persistent user environment variable was changed. `PYTHONPATH` was not set. The mock provider was used. No paid API was called. Nothing was staged or committed.

The earlier no-download command remains the historical failure: `pip install -e . --no-deps --no-build-isolation --no-index` exited 2 with `BackendUnavailable: Cannot import 'hatchling.build'`. This run used the authorized isolated build from the repository root:

`.\.venv\Scripts\python.exe -m pip install -e . --no-deps --disable-pip-version-check`

Exit code 0. pip was not upgraded. Runtime dependencies were not upgraded. The isolated build downloaded the declared requirement `hatchling` into a temporary build environment. `hatchling` is not installed in the virtual environment afterwards. `pyproject.toml` and lock files were not modified.

After the install, `_editable_impl_forgeflow_ai.pth` names `C:\Users\Foton\Desktop\forgeflow-ai` on all three lines. `direct_url.json` is `{"dir_info": {"editable": true}, "url": "file:///C:/Users/Foton/Desktop/forgeflow-ai"}`. Importing `forgeflow` with this interpreter from a directory outside the repository loads `C:\Users\Foton\Desktop\forgeflow-ai\forgeflow\__init__.py`. `C:\Users\Foton\Projects\forgeflow-ai\forgeflow\__init__.py` still exists on disk and is not the import path. `pip freeze` still prints the editable distribution as the git URL at `8486ed841c06a47f7ef294c72fdb83587f423001`. The file URL and the live import are the path evidence. Runtime freeze lines, excluding that editable line, gained and lost no packages. `python -m forgeflow.domain.seed --help` exited 0. `pyvenv.cfg` was not treated as proof of a broken environment.

Installed versions used for the later checks: pytest 9.1.1, pytest-asyncio 1.4.0, Ruff 0.16.5, Mypy 2.3.1, Alembic 1.19.1, SQLAlchemy 2.0.52, asyncpg 0.31.0, FastAPI 0.163.2, LangGraph 1.2.12, psycopg 3.3.6, pgvector 0.5.0.

Connection ownership, from the source and from `tests/integration/test_approval_pool_capacity.py` on the same disposable database, default pool 5 plus 10 overflow, timeout 30 seconds:

- Constructing an `AsyncSession` does not check out a physical connection. Checkout happens when the session begins a transaction or executes SQL.
- `acquire_pending` calls `session.begin()` and `SELECT ... FOR UPDATE NOWAIT`. That holds one SQLAlchemy connection until `complete` or `abort`.
- Approve does not query the industrial service before `resume`. A barrier inside `InvestigationRunner.resume`, before the original resume, measured peak `pool.checkedout()` equal to the number of in-flight approvals.
- `create_work_order` runs on the request session and commits that session. It needs a second SQLAlchemy connection while the lease still holds the first. PostgreSQL audit rows are inserted on the lease session in that same commit. The LangGraph saver uses psycopg and is outside this pool.
- Reject calls `work_orders` before resume, so it needs the second connection earlier. This matrix measured approve only.

| Concurrent approvals | Entered resume | Peak checked out | HTTP 200 | HTTP 504 | QueuePool timeout | Work orders | `approval_decided` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | 1 | 1 | 0 | 0 | 1 | 1 |
| 5 | 5 | 5 | 5 | 0 | 0 | 5 | 5 |
| 8 | 8 | 8 | 8 | 0 | 0 | 8 | 8 |
| 15 | 15 | 15 | 0 | 15 | 0 | 0 | 0 |
| 16 | 15 | 15 | 0 | 15 | 1 | 0 | 0 |

`checked_out_after` was 0 in every row. There was no HTTP 409 and no unexpected error. Counts are limited to the investigations started by that case. Width 15 fills the pool with leases. Each resume then needs one more SQLAlchemy connection for the work order, and none is free. The tool timeout is 15 seconds and the pool timeout is 30 seconds, so the result is HTTP 504 `tool_timeout`. All 15 roll back to `awaiting_approval` with no work order and no `approval_decided` row. That is circular waiting on the pool. It is not a foreign-key deadlock: `work_orders.source_investigation_id`, `approval_requests.investigation_id`, and `audit_events.investigation_id` are not foreign keys to `investigations.id`. Width 16 admits 15 into that wait, and the 16th receives `QueuePool` `TimeoutError`. Widths 1, 5, and 8 complete. They are not held inside `create_work_order`, so a width below capacity can drain as finished leases free a slot. Widths 9 through 14 were not measured. Concurrent reject and concurrent investigation creation were not re-measured at the default pool.

The pool-size-1 startup failure remains pre-existing. `SessionFactorySearcher.search` opens a short-lived session while the request session is already checked out. The approval lease is the Batch 2 connection. It is what keeps a connection checked out across `create_work_order`.

No pool setting was increased. No session-lifecycle change was implemented. Running `create_work_order` on the lease session would either commit the row lock when the work order commits, or delay that work-order commit until `lease.complete`. Both change transaction ownership. Keeping one pool slot free would avoid the 15-lease wait without moving the row lock, and would change overload from HTTP 504 to an explicit rejection. Neither change was implemented.

`seeded_plant` refuses a non-loopback host and refuses a live `current_database()` or `current_user` that does not match `DATABASE_URL`. It does not treat `forgeflow_ff02` as the only legal database. The CI service URL `postgresql+asyncpg://forgeflow:forgeflow@localhost:5432/forgeflow` matches that rule. The workflow file was not changed. CI itself was not observed.

`tests/contract/test_lakeforge_live.py` passed when `LAKEFORGE_ROOT` was set only for that process to `C:\Users\Foton\Desktop\lakeforge` (1 passed, exit code 0). The LakeForge tree was not modified. The full suite without that variable still skips this test. The skip is not a pass.

The Windows selector loop stays in the integration conftest. Production `open_checkpointer` does not choose a loop. pytest-asyncio 1.4.0 accepts `pytest_asyncio_loop_factories`. On Linux the hook returns `asyncio.new_event_loop`. The full suite on Windows executed the PostgreSQL tests; the hook did not skip them. A Windows process on `ProactorEventLoop` still cannot open the psycopg checkpointer.

| Check | Result |
| --- | --- |
| Isolated `pip install -e . --no-deps` | Exit code 0. Runtime dependency set unchanged |
| `pytest` on the disposable database, no `PYTHONPATH` | 214 passed, 1 skipped, 0 failed, exit code 0, 148.77s |
| `tests/contract/test_lakeforge_live.py` with `LAKEFORGE_ROOT` | 1 passed, exit code 0 |
| `ruff check forgeflow apps tests evals` | Exit code 0 |
| `ruff format --check forgeflow apps tests evals` | Exit code 0, 167 files |
| `mypy forgeflow apps evals` | Exit code 0, 117 files |
| `python -m evals` | Exit code 0. `task_completion_rate` 1.0. `retrieval_precision` 1.0 |
| `git diff --check` | Exit code 0. CRLF warnings only |

The one full-suite skip is `tests/contract/test_lakeforge_live.py` because `LAKEFORGE_ROOT` was unset for that process. FF-02 is not fully verified. No process was killed. Linux CI was not observed. This is not exactly-once execution.

### Approval admission

Recorded on 2026-12-05 on Windows, Python 3.13.0. The same disposable database and the repaired editable install were used. `PYTHONPATH` was not set. The mock provider was used. No paid API was called. Nothing was staged or committed. The pool settings stayed 5, 10, and 30 seconds.

Option B was implemented. Option A, moving the work-order commit into the lease transaction, was not. The lease, the work-order commit, the audit insert, and the checkpointer connection keep their previous boundaries.

`ApprovalAdmission` is built with the SQLAlchemy engine in `forgeflow/approval_admission.py`. One `Database` has one limiter. `acquire` takes a permit or fails before `acquire_pending` checks out a connection. It does not call `pool.checkedout()` and it does not wait. Release is idempotent and runs after the lease is aborted or committed, including 409, 404, tool failure, commit failure, and cancellation. In-memory approvals do not take a permit.

The budget is two SQLAlchemy connections per approval. A pool smaller than two connections has limit 0 and returns HTTP 503 `approval_unavailable`. A pool of two admits one approval. A larger pool leaves one slot outside the budget: `floor((pool_size + max_overflow - 1) / 2)`. The default pool admits 7. That leftover slot is not reserved against other handlers. The psycopg checkpointer is outside this pool and is not counted. A pool that cannot serve one approval is rejected at admission instead of being allowed to enter the circular wait.

HTTP 503 uses the existing error body. `approval_overloaded` means the permits are taken. `approval_unavailable` means the pool cannot serve one decision. The messages do not include pool sizes. There is no `Retry-After` header and no automatic retry. 401 and 403 are produced before a permit is taken. An admitted request can still receive 409. A 503 does not resume the graph, does not write a work order, does not write `approval_decided`, and does not change the investigation status.

Two application objects do not share a limiter. Both can be admitted. The row lock still returns 409 to the loser.

The earlier default-pool table, with 15 tool timeouts at width 15, remains the record from before this limit. After the limit, approve-only overlap on the same disposable database was:

| Concurrent approvals | Entered resume | Peak checked out at the barrier | HTTP 200 | HTTP 503 | HTTP 504 | QueuePool timeout |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | 1 | 1 | 0 | 0 | 0 |
| 5 | 5 | 5 | 5 | 0 | 0 | 0 |
| 7 | 7 | 7 | 7 | 0 | 0 | 0 |
| 8 | 7 | 7 | 7 | 1 | 0 | 0 |
| 14 | 7 | 7 | 7 | 7 | 0 | 0 |
| 15 | 7 | 7 | 7 | 8 | 0 | 0 |
| 16 | 7 | 7 | 7 | 9 | 0 | 0 |
| 30 | 7 | 7 | 7 | 23 | 0 | 0 |

Checked-out connections and permits were 0 afterwards. Eight simultaneous rejects produced 7 `rejected` results and one 503, with no work order for those investigations. A later approve completed after that wave. Seven held approvals still allowed one investigation create and `GET /api/v1/equipment`. Filling the remaining SQLAlchemy connections from the test made those seven approves return HTTP 504 `tool_timeout`. That mixed exhaustion is not prevented. Investigation creation's nested document-search session is unchanged.

`seeded_plant` now also requires `FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES=1`. A missing flag fails before a connection is opened. A remote host is refused even when the flag is set. The live database name and user must still match `DATABASE_URL`. CI sets the flag for its ephemeral `forgeflow` service and does not change the quality-gate commands. The flag was not pointed at the Compose database.

| Check | Result |
| --- | --- |
| `pytest` with `LAKEFORGE_ROOT` and the disposable database, no `PYTHONPATH` | 238 passed, 0 skipped, 0 failed, exit code 0, 112.28s |
| `ruff check forgeflow apps tests evals` | Exit code 0 |
| `ruff format --check forgeflow apps tests evals` | Exit code 0, 170 files |
| `mypy forgeflow apps evals` | Exit code 0, 118 files |
| `python -m evals` | Exit code 0. `task_completion_rate` 1.0. `retrieval_precision` 1.0 |

The LakeForge contract test ran in this suite because `LAKEFORGE_ROOT` was set for the process. No test was skipped. FF-02 is not fully verified. No process was killed. Linux CI was not observed. This is not exactly-once execution, and approval admission is not global pool protection.

### Linux CI authentication isolation

Recorded on 2026-12-05 after the developer pushed `61a6aa551052fbe8168ece6abd1d79d720df3930`. GitHub Actions run `47469999609`, job Backend checks, failed on Ubuntu with Python 3.12.16. `tests/integration/test_approval_pool_capacity.py:47` received HTTP 401 `{"error":{"code":"unauthenticated","message":"Invalid access token"}}` while creating an investigation. Approval admission did not run. The job exited 1.

The same log then reported `ValueError: I/O operation on closed file` from `logging.StreamHandler.emit`. The call stack was `persist_plant` logging `seed_persisted` during `seeded_plant` setup of a later parameter of the same test.

#### Root cause

Six test modules called `auth_headers()` while pytest imported them:

- `tests/integration/test_approval_admission.py`
- `tests/integration/test_approval_http.py`
- `tests/integration/test_approval_pool_capacity.py`
- `tests/integration/test_approval_postgres_recovery.py`
- `tests/unit/test_approval_concurrency.py`
- `tests/unit/test_approval_review.py`

There were 15 such assignments, including function defaults bound to those tokens. Collection happens before the autouse `test_environment` fixture sets `FORGEFLOW_AUTH_SECRET` and clears the settings cache. `auth_headers()` signs with `get_settings()` at the moment it is called. `parse_token()` checks the HMAC against the settings active for the request. GitHub Actions does not set the test secret before collection, and the checkout has no `.env`, so collection used the default `Settings` secret. The fixture then installed a different secret. The already signed bearer token failed verification, and the request returned 401 before admission control.

The local suite on this commit had passed when the process environment already held the same secret the fixture installs. Collection and request verification then agreed, so the defect stayed hidden. It is not dependent on Linux or on Python 3.12. Before this correction, a clean Windows Python 3.13 process with no `FORGEFLOW_AUTH_SECRET` failed `tests/unit/test_approval_concurrency.py::test_overlapping_approve_and_reject_resume_once` with `assert 401 == 200`. A separate process confirmed the response body was `Invalid access token`. The same test passed when the process secret matched the fixture secret, and it failed again when the process secret was different. The repository `.env` was not present and was not modified. Local secret values were not printed.

#### Correction

Those modules now call `auth_headers()` from the test body or from a helper invoked by the test, after `test_environment` has run. `tests/conftest.py` adds function-scoped `engineer_headers`, `manager_headers`, and `admin_headers` fixtures that depend on `test_environment`. No function default captures a token at import. Production token validation, HMAC verification, the default auth secret, and token lifetime are unchanged. The CI workflow was not given the test secret as a substitute fix.

`tests/unit/test_auth_header_isolation.py` parses the test tree and fails if any module calls `auth_headers()` at import time, including a function default. The same module accepts fixture headers for engineer, manager, and admin, rejects a token signed under a different secret with 401 `Invalid access token`, and still returns 403 when an engineer approves. Existing approval tests still require 409 for a conflicting decision and 503 for admission overload.

#### Secondary logging error

`test_default_pool_approvals_stop_at_admission` requests `capsys`. `configure_logging` attaches a `StreamHandler` to the `sys.stdout` object it sees, which is pytest's capture stream for that test. Pytest closes the stream when the test ends and leaves the handler on the root logger. The next parameter's `seeded_plant` fixture logs `seed_persisted` into the closed stream. Alembic's own migration lines in that captured setup were written successfully; Alembic was not the component that raised.

The sequence was reproduced locally without PostgreSQL: `create_app()` under `capsys`, then a following test log whose captured stderr contained `closed file`. An autouse fixture in `tests/conftest.py` now removes only root handlers whose stream is already closed, both before and after each test. Pytest capture stays enabled. Logging errors are not suppressed. Application security and audit logging is unchanged. `configure_logging` was not changed to follow the current `sys.stdout`; that would be a production logging change and was not authorized.

`tests/unit/test_log_capture_lifecycle.py` covers the two-test sequence.

#### Local regression verification

Recorded on 2026-12-05 on Windows, Python 3.13.0, against a new disposable PostgreSQL 16 container published only on `127.0.0.1:5433`. `FORGEFLOW_ALLOW_DESTRUCTIVE_FIXTURES=1` and `LAKEFORGE_ROOT` were set for that process. `FORGEFLOW_AUTH_SECRET` was unset, so collection could not reuse the fixture secret. `PYTHONPATH` was unset. The repaired editable install was used. The mock provider was used. No paid API was called.

| Check | Result |
| --- | --- |
| Same unit test with no initial auth secret, before the correction | 1 failed, exit code 1. `assert 401 == 200` |
| Same response body, before the correction | `unauthenticated` / `Invalid access token` |
| Same unit test with the process secret equal to the fixture secret, before the correction | 1 passed, exit code 0 |
| Same unit test with a different process secret, before the correction | 1 failed, exit code 1 |
| Affected modules, auth regression, logging regression, and security tests after the correction, no initial auth secret | 73 passed, exit code 0, 79.10s |
| Each affected module in its own process, no initial auth secret | admission 10, HTTP 5, pool capacity 8, recovery 7, concurrency 10, review 15, header isolation 2; each exit code 0 |
| `pytest` full suite, no initial auth secret | 242 passed, 0 failed, 0 skipped, exit code 0, 112.69s |
| `ruff check forgeflow apps tests evals` | Exit code 0 |
| `ruff format --check forgeflow apps tests evals` | Exit code 0, 172 files |
| `mypy forgeflow apps evals` | Exit code 0, 118 files |
| `python -m evals --output-dir evals/reports` | Exit code 0. `task_completion_rate` 1.0. `retrieval_precision` 1.0 |

The pool-capacity matrix still admits 7 and returns 503 for every decision above 7, with no 409, 504, or pool timeout. The logging regression found no `closed file` error. Relative links in `README.md` and `docs/` were checked locally after this section was written.

#### Verification still required

The correction was executed on Windows with Python 3.13. An existing Linux Python 3.12 interpreter was present, but it did not have the project dependencies, and no new environment was created. Windows results do not establish that GitHub Actions on Ubuntu Python 3.12 will pass. FF-02 is not fully closed. Mixed-workload pool exhaustion, process-kill recovery, and Windows Proactor production remain outstanding. This is not exactly-once execution, and approval admission is not global pool protection.
