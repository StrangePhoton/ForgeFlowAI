# Approval Concurrency and Transaction Safety

This document describes how ForgeFlow lets one approval decision resume an investigation, and what happens when two decisions arrive together or the winner fails partway through. It is for engineers who need to change or review the approval path.

Related records: [ADR-009](../adr/0009-approval-decision-serialization.md) (decision), [ADR-004](../adr/0004-human-approval.md) (interrupt and work-order idempotency), [improvement-history.md](../improvement-history.md) (finding FF-02).

## 1. The path that decides

`POST /api/v1/approvals/{id}/approve` and `POST /api/v1/approvals/{id}/reject` both call `_resume` in `forgeflow/api/routes/investigations.py`.

The route dependency `NeedApprovalDecide` requires `approvals:decide` before the body is used. A principal without that permission receives HTTP 403 and never reaches the store.

On resume, LangGraph continues from the `request_approval` interrupt into `execute_action` (`forgeflow/agent/nodes/investigation.py`). Approve grants the `ApprovalGate` for `investigation:{id}:create_work_order` and calls `create_work_order`. Reject returns `status=rejected` and does not create a work order. That node does not call the LLM. The LLM calls happen earlier, while the investigation is first running and before it interrupts.

After resume, the handler stores the `InvestigationResult` and appends `approval_decided`. An approve also appends `work_order_created`.

## 2. The race

Before FF-02, `_resume` did the following in order:

1. `store.get(investigation_id)` and require `status == awaiting_approval`.
2. `await runner.resume(...)`.
3. `store.put(result)`.
4. Append the audit events.

Steps 1 and 2 are a time-of-check to time-of-use gap. The check is "this investigation is waiting". The use is "resume it". The `await` in between is a point where another request on the same event loop can run. Both requests can pass step 1.

A reproduction patched `InvestigationRunner.resume` so that it waited until two callers had entered, then let both continue. Both requests returned HTTP 200 with `status=rejected`. `create_work_order` ran once. The stored result was `rejected` with no work order. The audit log contained two `approval_decided` events. The idempotency key collapsed the work orders and did nothing about the decision, the stored status, or the audit log.

That is the defect FF-02 closes.

## 3. What the idempotency key covers

`create_work_order` uses `investigation:{id}:create_work_order`. In PostgreSQL that column has a unique index. A second insert hits `IntegrityError` and the service returns the existing row. The in-memory reader checks the same key in its list.

The key answers "has this investigation already created its work order?" It does not answer "has a decision already been accepted?" Reject creates no work order, so two rejects are not stopped by the key. An approve followed by a reject can create one work order and then store `rejected`.

Idempotency here means a repeated write returns the same work order. It does not mean the approval handler runs once.

## 4. The lease

`InvestigationStore.acquire_pending` returns an `ApprovalLease`. The lease is the right to finish one pending decision.

`complete(result)` stores that result and releases the right. `abort()` releases the right and does not change the stored investigation.

The handler acquires the lease before it touches the graph. The loser does not call `runner.resume`.

### 4.1 In-memory store

`MemoryInvestigationStore` keeps `_claims: set[str]`. `acquire_pending` does four things with no `await`:

1. Missing id → HTTP 404.
2. Id already in `_claims` → HTTP 409 `conflict`.
3. Status other than `awaiting_approval` → HTTP 404.
4. Add the id to `_claims` and return the lease.

asyncio can switch tasks only at `await`. With no `await` between the check and the insert, two coroutines on one event loop cannot both pass step 2. Different ids are different set members, so two investigations proceed together.

The set lives on the store object. A second process has its own set. The in-memory backend is the test and single-process backend. It is not a multi-worker lock.

### 4.2 PostgreSQL store

`PostgresInvestigationStore.acquire_pending` opens a session, begins a transaction, and runs:

```sql
SELECT * FROM investigations WHERE id = :id FOR UPDATE NOWAIT
```

`FOR UPDATE` locks the row for the rest of the transaction. `NOWAIT` tells PostgreSQL not to wait: if another transaction holds the lock, this statement fails with SQLSTATE `55P03` (`lock_not_available`). The store maps that state to `ConflictError`, which the existing `ForgeFlowError` handler renders as HTTP 409 `{ "error": { "code": "conflict", "message": ... } }`.

The session stays open until `complete` commits the status, payload, and approval-queue row, or `abort` rolls back. Closing the connection, including a process crash, rolls the transaction back and releases the lock. There is no `deciding` column. A crash cannot leave a claim that has to be expired by a sweeper.

A second `PostgresInvestigationStore` with its own session is enough to observe the lock. The guarantee is the database, not a lock inside one Python process. Workers that do not share this database do not share the lock.

The status check uses the JSON payload, which is what `get` returns. The row's `status` column is updated together with the payload in `complete` and `put`.

## 5. Why the lock stays open during resume

A lock held only around a compare-and-set, then released before `resume`, reopens the race: the second request can start as soon as the first releases, while the first is still inside the graph.

The resume that follows this interrupt is `execute_action`. It grants the gate and performs one tool call. It does not generate the report and it does not call the provider. Holding the investigation row lock for that call keeps the decision and the stored result in one order: no other request can acquire the row until the winner has committed or aborted.

The work order is committed on the request's industrial session, which is a different connection from the lease. The graph checkpoint is a third connection (`MemorySaver` or the LangGraph PostgreSQL saver). The lease transaction does not enlist those two. Section 7 describes what that split means when the process dies.

The pool default is `database_pool_size=5` and `database_max_overflow=10`, with `pool_timeout` of 30 seconds. `get_session` creates the request `AsyncSession` without checking out a connection. Checkout happens on `begin` or the first SQL statement. `acquire_pending` checks out one connection for the row lock and holds it until `complete` or `abort`. Approve does not use the request session before `resume`. `create_work_order` then executes on that session and commits it, so the work-order statement needs a second SQLAlchemy connection while the lease still holds the first. Reject calls `work_orders` before resume and needs that second connection earlier. Document search during startup opens `SessionFactorySearcher`'s session while the request session is already checked out. With one connection and no overflow, startup returns HTTP 500 `tool_error` for `search_documentation`. With two connections and no overflow, an approve paused at resume entry holds the lease connection, and the other investigation's reject raises `QueuePool` `TimeoutError` when it cannot check out a connection for `work_orders`. The default pool was not raised. The checkpointer connection is psycopg and is not part of this pool. Section 10 records the default-pool measurements.

## 6. Responses

| Situation | Response |
| --- | --- |
| No `approvals:decide` | 403, before any lease |
| Unknown id, or status is already terminal | 404 |
| Another request holds the lease | 409 |
| This request wins | 200 and the `InvestigationResult` |
| The graph checkpoint is already terminal while the row still says `awaiting_approval` | 200 with that terminal result, and no second `resume`. The audit event is `approval_recovered`, not a new `approval_decided` |
| Checkpoint `next` is non-empty and there is no interrupt | 409. The run is not marked completed |
| A work order with this investigation's idempotency key already exists, and the checkpoint is still interrupted | Reject returns 409 and does not resume. Approve may resume; `create_work_order` returns the existing row |

A completed decision stays 404 on purpose. Existing clients and `tests/unit/test_investigation_api.py` treat a second approve as "nothing is pending", not as a conflict. 409 means "someone is deciding this now".

## 7. Failure and a second attempt

`InvestigationRunner.checkpoint_view` reads the checkpoint and does not reuse `_to_result`. That helper rewrites an unrecognized `run_status` to `completed` when no interrupt is present, which is how a normal response is shaped. It is the wrong evidence for recovery. A live checkpoint with `run_status=running` and `next=("retrieve_alarms",)` was classified as `completed` by the old helper and is now `incomplete`.

- An open interrupt and no `work_order` in the checkpoint is `resumable`. The handler may apply the request.
- `next` empty, no interrupt, and `run_status` of `completed` or `rejected` is `terminal`. A rejected checkpoint that also contains a work order is not treated as terminal.
- Anything else is `incomplete`. The handler returns 409 and does not store `completed`.

`committed_outcome` returns the result only for a terminal view. `None` means resumable or incomplete. It does not by itself authorize a reject.

The handler uses that in two places.

**Before resume.** If the checkpoint is already terminal, the lease stores it and returns it. This is the retry after a crash that committed the graph or the work order and died before `lease.complete`. The row was still `awaiting_approval`, so `acquire_pending` succeeds, but `resume` is not called again.

**If resume raises.** `committed_outcome` is read again. `None` aborts the lease, leaves the row pending, and the exception propagates. A later request may approve or reject. A terminal result is stored and audited, and the exception still propagates. The caller sees the error. The stored investigation matches the decision that already happened, so a conflicting retry receives 404 rather than a second outcome.

`_recorded_decision` writes `approve` when a work order exists and `reject` when the status is `rejected`. A reject path that failed after creating nothing is not audited as a successful reject.

Cancellation uses the same split. A `CancelledError` before the graph commits aborts the lease. A cancel after the graph has a terminal result stores that result, then the cancellation propagates.

This is not exactly-once execution.

- Two overlapping requests: one resume, or one read of an already terminal checkpoint. That part is exclusive because of the lease.
- One request that fails before the graph commits: zero resumes that stuck, and a later request may resume once. The failed attempt did enter `resume` if the exception came from inside it.
- A kill after the work-order commit and before the checkpoint records that work order: the row can still be `awaiting_approval` and the interrupt can still be open. Reject returns 409. Approve resumes, and `create_work_order` returns the existing row. This was exercised in memory by inserting the work order and then rejecting, then approving. It was not exercised by killing a process.
- A kill after the checkpoint is terminal and before `lease.complete`: the next request stores that checkpoint and writes `approval_recovered`. The caller is not recorded as the original approver. This was exercised by writing the pending result back after a successful approve. It was not exercised by killing a process.
- A kill after the checkpoint advances and before either the work order or the investigation row commits is not given a separate guarantee. If `next` is non-empty and there is no interrupt, the next request receives 409. The implementation does not claim that every crash window runs the tool once.

Do not put the row back to `awaiting_approval` after a work order or a terminal checkpoint exists. That would let a later reject overwrite an approve that already wrote.

## 8. What was not changed

- `ApprovalGate` is still the tool-layer grant. Losing the lease never grants it.
- Self-approval rules are unchanged (FF-03 is not this change).
- The approval-queue table is still updated by the existing `_sync_approval_row` (FF-04 is not this change).
- No migration, no new service, no new dependency.

## 9. How the tests hold the race still

The unit tests replace `InvestigationRunner.resume` with a function that increments a counter, sets an `asyncio.Event`, and waits on a second event. The test starts approve, waits until that event is set, then sends reject, then releases the first call. The wait is the synchronization point. The test does not sleep.

The assertions are on the HTTP status, the resume counter, the stored investigation, the audit events, and the work-order list. A helper that only returned "winner" would not be enough.

`tests/integration/test_approval_claim.py` uses two `PostgresInvestigationStore` instances and two sessions against PostgreSQL. It does not mock `FOR UPDATE`. It passed on the disposable database, including 50 overlaps. `tests/integration/test_approval_http.py` drives the HTTP handlers, including two application instances. Those tests, the restart tests, and `tests/integration/test_approval_postgres_recovery.py` also passed there. The Windows test process uses a selector loop because psycopg async mode rejects `ProactorEventLoop`. Production code does not switch the loop.

`execute_action` does not call the LLM. The tool timeout default is 15 seconds (`MCP_TOOL_TIMEOUT_SECONDS`). The lease holds one SQLAlchemy connection from `session.begin()` until commit or rollback. The request session is not checked out until it runs SQL. On approve that SQL is `create_work_order`, after resume has started. Approval audit rows on PostgreSQL are added to the lease session before commit, so they do not take another SQLAlchemy connection. The LangGraph saver uses psycopg and is outside this pool. A measured pool of two connections with no overflow could not run a second approval's `work_orders` query while the first lease was held. `work_orders.source_investigation_id`, `approval_requests.investigation_id`, and `audit_events.investigation_id` are not foreign keys to `investigations.id`. No foreign-key deadlock was observed. A pool timeout or a tool timeout from a nested checkout is not a database deadlock.

## 10. Default pool measurement

`tests/integration/test_approval_pool_capacity.py` starts independent investigations, then approves them together. `InvestigationRunner.resume` waits until every request has entered, samples `pool.checkedout()`, and only then calls the original resume. The pool settings are the defaults: 5 plus 10 overflow, 30 second checkout timeout. The tool timeout default is 15 seconds.

| Concurrent approvals | Entered resume | Peak checked out | HTTP 200 | HTTP 504 | QueuePool timeout |
| --- | --- | --- | --- | --- | --- |
| 1 | 1 | 1 | 1 | 0 | 0 |
| 5 | 5 | 5 | 5 | 0 | 0 |
| 8 | 8 | 8 | 8 | 0 | 0 |
| 15 | 15 | 15 | 0 | 15 | 0 |
| 16 | 15 | 15 | 0 | 15 | 1 |

At the barrier the peak equals the number of approvals that entered. That is the lease connection. The request session is still idle. After release, `create_work_order` needs one more connection. Width 15 has no free slot, so every tool hits the 15 second timeout and the handler returns HTTP 504. The leases roll back. Those investigations stay `awaiting_approval`, with no work order and no `approval_decided` row. Checked-out connections return to 0. Width 16 adds one `QueuePool` timeout for the request that never entered resume. Widths 1, 5, and 8 finish. Widths 9 through 14 were not measured, and the requests were not held inside `create_work_order`, so a passing width only shows that the run drained. It does not show that every second checkout was simultaneous.

This circular wait is the Batch 2 lease plus the existing separate commit in `create_work_order`. The startup failure at pool size 1 is older: document search opens its own session while the request session is already checked out. No connection leak was observed.

The pool was not enlarged. The lease was not released before the tool. Moving the work-order insert onto the lease session would change when that insert commits relative to the investigation row. Section 11 is the admission limit that was added after this measurement.

## 11. Approval admission

`ApprovalAdmission` is created with the SQLAlchemy engine. One `Database` has one limiter. Acquiring a permit does not check out a connection and does not wait. The critical section holds a `threading.Lock` and does not await. Release is idempotent and runs on the way out of the HTTP decision, including success, 409, 404, tool failure, commit failure, and cancellation.

The budget counts two SQLAlchemy connections per approval: the lease, and the request session used by `work_orders` or `create_work_order`. Audit rows stay on the lease session. The psycopg checkpointer is outside this pool and is not counted.

`approval_admission_limit` is 0 when `pool_size + max_overflow` is less than 2. Those requests receive HTTP 503 `approval_unavailable` and do not call `acquire_pending`. A pool of exactly 2 admits 1 approval. A larger pool leaves one slot outside the budget and admits `floor((capacity - 1) / 2)`. The default 5 plus 10 overflow admits 7. The leftover slot is not locked against equipment reads, investigation startup, or health checks.

In-memory approvals do not take a permit. They do not hold the PostgreSQL lease connection.

Response order for PostgreSQL approvals:

1. Missing or invalid credentials: 401, before a permit.
2. Missing `approvals:decide`: 403, before a permit.
3. No permits left: 503 `approval_overloaded`. The graph does not run. No work order and no `approval_decided` row are written. The investigation status does not change.
4. Pool cannot serve one approval: 503 `approval_unavailable`, with the same absence of side effects.
5. Admitted, and another request holds the row, or the checkpoint is incomplete, or reject sees a durable work order: 409.
6. Admitted and the decision finishes: 200.

There is no `Retry-After` header. The server does not know how long the in-flight tool will run, and it does not retry the decision.

Two `create_app()` instances each build a `Database`. Their limiters are not the same object. Both can be admitted. The loser of the row lock still receives 409. Admission does not replace `FOR UPDATE NOWAIT`.

Measured on the disposable database after admission, default pool, approve only, with admitted resumes held until every excess request had returned:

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

Checked-out connections and permits were 0 after each case. Successful rows were `completed` with one work order and one `approval_decided`. Overloaded rows stayed `awaiting_approval`. A separate reject case of 8 produced 7 `rejected` results and one 503, with no work order for those investigations. After an overloaded wave, a new approve completed, so the permit count had been released.

Seven held approvals still left room for one investigation create and `GET /api/v1/equipment`. Holding the other eight SQLAlchemy connections from the test, while those seven leases were outstanding, made each approve return HTTP 504 `tool_timeout`. Permits and checked-out connections returned to 0, and those investigations stayed `awaiting_approval`. Admission did not prevent that. Investigation startup can still open a second session while its request session is checked out. That nested checkout is unchanged.

A Windows process on `ProactorEventLoop` still cannot open the psycopg checkpointer. No process was killed. This is not exactly-once execution.
