# ADR-009: Serialize competing approval decisions

## Status

Accepted. Addresses audit finding FF-02. Implementation and verification status are tracked in [improvement-history.md](../improvement-history.md).

## Context

Approve and reject both resume one LangGraph thread, then store the investigation result and write audit events. Before this change the handler loaded the investigation, called `InvestigationRunner.resume`, and stored the result afterwards. Two overlapping requests could both observe `awaiting_approval` and both resume the thread.

The work-order idempotency key `investigation:{id}:create_work_order` prevents a second work-order row. It does not choose between approve and reject, and it does not prevent a second audit event or a later store from overwriting the first outcome.

[ADR-004](0004-human-approval.md) remains the decision for the interrupt, the approval gate, and work-order idempotency. This record covers only which request is allowed to resume.

## Decision

An approval request must acquire an exclusive lease on a pending investigation before it reads the graph or resumes it.

- The in-memory store keeps a process-local set of investigation ids. `acquire_pending` checks the id, the claim set, and `awaiting_approval`, then inserts the id, with no `await` between the check and the insert. `complete` stores the result and drops the claim. `abort` drops the claim and leaves the stored result unchanged. A second process does not see this set.
- The PostgreSQL store opens a transaction and runs `SELECT ... FROM investigations WHERE id = :id FOR UPDATE NOWAIT`. The transaction stays open until `complete` commits the new status and approval-queue row, or `abort` rolls it back. A second session receives SQLSTATE `55P03` and the API returns HTTP 409 `conflict`. Lock release on disconnect is PostgreSQL's behavior: a crashed worker does not leave a persisted "deciding" status. No migration adds one.
- Authorization still runs before the lease. `approvals:decide` is a route dependency, so a caller without that permission receives 403 and does not acquire a claim. An approve whose stored result has no pending approval releases the lease and returns the existing tool-authorization error.
- After the lease is held, the handler reads the graph checkpoint. A terminal checkpoint (`next` empty, no interrupt, `run_status` already `completed` or `rejected`) is stored and returned. The handler does not call `resume`, and it does not rewrite a non-terminal `run_status` into `completed`. An incomplete checkpoint returns HTTP 409. Resume runs only for an open interrupt with no work order. That resume is `execute_action`: one tool call, no LLM. The row lock is held across that call. It is not held across investigation startup or report generation.
- A work order committed under `investigation:{id}:create_work_order` blocks a later reject while the checkpoint is still interrupted. The handler does not invent a completed investigation from the work-order row. Approve may resume; the tool returns the existing row.
- Every acquired lease is released on the way out, including construction failure, checkpoint-read failure, cancellation, and commit failure. Releasing the lock is resource cleanup. The next request still has to pass the checkpoint and work-order checks before it can decide.
- PostgreSQL `complete` inserts the approval audit rows in the same transaction as the investigation update. The in-memory audit log is updated after the result is stored. A failure between those two steps leaves the decision stored and the approval events missing; a later approval request receives 404 and does not backfill them.
- A later request that adopts a checkpoint it did not just resume writes `approval_recovered`. `username`, `actor_id`, and `request_id` are null. `details.original_actor` is `unknown` and `details.recovery_actor` is the caller. It does not write `approval_decided` or `work_order_created` for that caller. The checkpoint does not store the original principal, and no migration was added to persist one.
- If resume raises and the checkpoint is still interrupted with no work order, the lease is aborted and a later request may decide. If this request's resume left a terminal checkpoint, that result is stored with this request's principal, and the original exception still propagates.
- A decision that has already been stored is not a 409. The next request finds a non-pending status and receives the existing 404.

Different investigation ids take different claims. They are not serialized with each other.

## Alternatives considered

| Alternative | Why not chosen |
| --- | --- |
| `asyncio.Lock` only | Correct inside one process. Invisible to a second API worker using PostgreSQL. |
| Redis or another lock service | New infrastructure. PostgreSQL already stores the investigation row. |
| A persisted `deciding` status | Requires a migration and a recovery rule for a claim whose owner died. `FOR UPDATE` releases on disconnect without a new status. |
| `SELECT ... FOR UPDATE` without `NOWAIT` | The loser waits, then resumes after the winner commits, and can treat a finished decision as a second execution. `NOWAIT` makes the conflict visible as 409. |
| Rely on the work-order unique key | A reproduced overlap accepted both decisions, stored the later status, and wrote two `approval_decided` events. One work order was created. The key did not serialize the decision. |
| Hold one transaction across the checkpointer and the investigation row | The checkpointer uses its own connection. A single transaction would not cover it without a larger change to LangGraph's saver. |

## Consequences

- Overlapping approve and reject calls produce one resume. The loser receives HTTP 409 while the lease is held, then 404 after the winner is stored.
- In-memory claims are process-local. PostgreSQL row locks hold across sessions and processes that share the database.
- The investigation row lock does not cover the checkpointer connection or the industrial session that commits a work order. A process kill after those commits and before `lease.complete` leaves `awaiting_approval` in the row. The next request stores the checkpoint's terminal result instead of resuming again. This is at-least-once resume with idempotent work-order creation, not exactly-once execution.
- The pool default is 5 connections plus 10 overflow, with a 30 second checkout timeout. `get_session` constructs the request `AsyncSession` without checking out a connection. `acquire_pending` checks out one connection for `SELECT ... FOR UPDATE NOWAIT` and holds it until `complete` or `abort`. Approve does not run industrial SQL before `resume`. `create_work_order` then uses the request session and commits it, so that statement needs a second SQLAlchemy connection while the lease still holds the first. Reject queries work orders before resume and needs the second connection earlier. The checkpointer uses a separate psycopg connection. A disposable-database run with two SQLAlchemy connections and no overflow timed out the other investigation's reject while one approve was paused at resume entry. With the default pool, 15 concurrent approves filled every slot with leases; each then failed HTTP 504 `tool_timeout` inside `create_work_order` and rolled back. That is circular waiting on the pool, not a foreign-key deadlock. The pool size was not increased, and the request session was not redesigned. A change that commits the work order on the lease session, or that admits one fewer approval than the pool capacity, needs a separate approval before implementation.
- HTTP 409 is new for this path. A repeated decision after completion stays HTTP 404.
- PostgreSQL approvals take a process-local permit before `acquire_pending`. The permit lives on the application `Database`, so one pool has one limiter. The default pool admits 7 approvals. Each approval is budgeted as two SQLAlchemy connections, and one slot is left outside that budget. The request fails immediately with HTTP 503 `approval_overloaded` when the permits are taken, or HTTP 503 `approval_unavailable` when the pool has fewer than two connections. It does not wait, does not resume the graph, and does not write a decision. Authentication and authorization still run first. 409 remains the response for an admitted request that loses the row lock or finds an incomplete checkpoint. In-memory approvals do not use the limiter. Two application instances have two pools and two limiters. The row lock is still what serializes them. Other HTTP handlers are not admitted, so they can still fill the pool.
- Maker-checker policy (FF-03) and approval-queue schema changes (FF-04) are not part of this decision.
