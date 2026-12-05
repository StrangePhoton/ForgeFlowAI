"""Real PostgreSQL checks for approval transactions, recovery, and pool use.

`seeded_plant` resets the target database. These tests run only against the
disposable FF-02 database.
"""

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from forgeflow.agent.models import (
    EvidenceBundle,
    InvestigationPlan,
    InvestigationReport,
    InvestigationResult,
    PendingApproval,
)
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.app import create_app
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.domain.models import AuditEventRow, InvestigationRecord, WorkOrder
from forgeflow.errors import NotFoundError
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.security.audit import AuditEvent
from forgeflow.services.industrial import IndustrialQueryService
from forgeflow.services.investigations import PostgresInvestigationStore
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import auth_headers
from tests.integration.conftest import apply_migrations

MANAGER = auth_headers("maintenance_manager")
ADMIN = auth_headers("admin")
ENGINEER = auth_headers("engineer")


def _pending(investigation_id: str) -> InvestigationResult:
    return InvestigationResult(
        request="Investigate",
        equipment_code="CNC-042",
        plan=InvestigationPlan(),
        evidence=EvidenceBundle(),
        report=InvestigationReport(title="t", summary="s"),
        status="awaiting_approval",
        investigation_id=investigation_id,
        approval=PendingApproval(
            investigation_id=investigation_id,
            tool_name="create_work_order",
            risk="high",
            proposal={"tool": "create_work_order"},
        ),
    )


def _events(investigation_id: str) -> list[AuditEvent]:
    now = datetime.now(UTC)
    actor = uuid4()
    return [
        AuditEvent(
            id=uuid4(),
            occurred_at=now,
            event_type="approval_decided",
            status="ok",
            username="manager",
            role="maintenance_manager",
            actor_id=actor,
            investigation_id=investigation_id,
            details={"decision": "reject"},
        ),
        AuditEvent(
            id=uuid4(),
            occurred_at=now,
            event_type="approval_recovered",
            status="ok",
            username=None,
            role=None,
            actor_id=None,
            investigation_id=investigation_id,
            details={"original_actor": "unknown", "recovery_actor": "admin"},
        ),
    ]


async def _insert(database: Database, investigation_id: str) -> None:
    now = datetime.now(UTC)
    async with database.session_factory() as session:
        session.add(
            InvestigationRecord(
                id=UUID(investigation_id),
                status="awaiting_approval",
                payload=_pending(investigation_id).model_dump(mode="json"),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()


async def _visible(database: Database, investigation_id: str) -> tuple[str | None, list[str]]:
    async with database.session_factory() as session:
        row = await session.get(InvestigationRecord, UUID(investigation_id))
        audits = (
            await session.scalars(
                select(AuditEventRow)
                .where(AuditEventRow.investigation_id == investigation_id)
                .order_by(AuditEventRow.occurred_at)
            )
        ).all()
        status = row.status if row is not None else None
        return status, [item.event_type for item in audits]


def _checked_out(database: Database) -> int:
    return int(database.engine.pool.checkedout())


@pytest.fixture
def durable_settings(monkeypatch: pytest.MonkeyPatch, test_environment: None) -> None:
    del test_environment
    monkeypatch.setenv("CHECKPOINT_BACKEND", "postgres")
    get_settings.cache_clear()


async def _start(client: AsyncClient) -> str:
    started = await client.post(
        "/api/v1/investigations",
        headers=ENGINEER,
        json={"request": "Investigate overheating on CNC-042"},
    )
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["status"] == "awaiting_approval"
    return str(body["investigation_id"])


async def _post(
    client: AsyncClient,
    investigation_id: str,
    action: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, str | None]:
    response = await client.post(
        f"/api/v1/approvals/{investigation_id}/{action}",
        headers=headers or MANAGER,
        json={"decision": action},
    )
    status = response.json().get("status")
    return response.status_code, status if isinstance(status, str) else None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_investigation_and_audit_commit_or_roll_back_together(
    require_postgres: None,
) -> None:
    del require_postgres
    apply_migrations()
    database = Database(get_settings())
    investigation_id = str(uuid4())
    store = PostgresInvestigationStore(database.session_factory)
    try:
        await _insert(database, investigation_id)
        lease = await store.acquire_pending(investigation_id)
        seen = 0
        original_add = lease._session.add

        def fail_second_audit(obj: object) -> None:
            nonlocal seen
            if isinstance(obj, AuditEventRow):
                seen += 1
                if seen == 2:
                    raise RuntimeError("second audit row was not inserted")
            original_add(obj)

        lease._session.add = fail_second_audit  # type: ignore[method-assign]
        finished = _pending(investigation_id).model_copy(
            update={"status": "rejected", "approval": None}
        )
        with pytest.raises(RuntimeError, match="second audit"):
            await lease.complete(finished, _events(investigation_id))
        await lease.abort()
        status, kinds = await _visible(database, investigation_id)
        assert status == "awaiting_approval"
        assert kinds == []
        assert seen == 2

        again = await store.acquire_pending(investigation_id)

        async def fail_commit() -> None:
            raise RuntimeError("commit failed")

        again._session.commit = fail_commit  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="commit failed"):
            await again.complete(finished, _events(investigation_id))
        await again.abort()
        status, kinds = await _visible(database, investigation_id)
        assert status == "awaiting_approval"
        assert kinds == []

        committed = await store.acquire_pending(investigation_id)
        await committed.complete(finished, _events(investigation_id))
        status, kinds = await _visible(database, investigation_id)
        assert status == "rejected"
        assert kinds == ["approval_decided", "approval_recovered"]
        with pytest.raises(NotFoundError):
            await store.acquire_pending(investigation_id)
        assert _checked_out(database) == 0
    finally:
        await database.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cancellation_during_acquire_returns_the_connection(
    require_postgres: None,
) -> None:
    del require_postgres
    apply_migrations()
    database = Database(get_settings())
    investigation_id = str(uuid4())
    store = PostgresInvestigationStore(database.session_factory)
    entered = asyncio.Event()
    original_begin = AsyncSession.begin

    async def blocked_begin(self: AsyncSession) -> None:
        await original_begin(self)
        entered.set()
        await asyncio.sleep(30)

    try:
        await _insert(database, investigation_id)
        AsyncSession.begin = blocked_begin  # type: ignore[method-assign]
        task = asyncio.create_task(store.acquire_pending(investigation_id))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _checked_out(database) == 0
        AsyncSession.begin = original_begin  # type: ignore[method-assign]
        lease = await store.acquire_pending(investigation_id)
        await lease.abort()
        assert _checked_out(database) == 0
    finally:
        AsyncSession.begin = original_begin  # type: ignore[method-assign]
        await database.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_terminal_checkpoint_is_not_attributed_to_the_recovery_actor(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            pending = await app.state.investigation_store.get(investigation_id)
            assert pending is not None
            approved = await _post(client, investigation_id, "approve")
            assert approved == (200, "completed")
            async with app.state.database.session_factory() as session:
                row = await session.get(InvestigationRecord, UUID(investigation_id))
                assert row is not None
                row.status = pending.status
                row.payload = pending.model_dump(mode="json")
                await session.commit()
            recovered = await _post(client, investigation_id, "reject", ADMIN)
            assert recovered == (200, "completed")
            async with app.state.database.session_factory() as session:
                audits = (
                    await session.scalars(
                        select(AuditEventRow).where(
                            AuditEventRow.investigation_id == investigation_id
                        )
                    )
                ).all()
                stored = await session.get(InvestigationRecord, UUID(investigation_id))
            decided = [item for item in audits if item.event_type == "approval_decided"]
            recovered_events = [item for item in audits if item.event_type == "approval_recovered"]
            assert stored is not None
            assert stored.status == "completed"
            assert [item.username for item in decided] == ["manager"]
            assert len(recovered_events) == 1
            assert recovered_events[0].username is None
            assert recovered_events[0].details["original_actor"] == "unknown"
            assert recovered_events[0].details["recovery_actor"] == "admin"
            assert _checked_out(app.state.database) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_incomplete_checkpoint_and_prior_work_order_stay_unresolved(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            async with app.state.database.session_factory() as session:
                service = IndustrialQueryService(session)
                runner = InvestigationRunner(
                    tools=build_tool_gateway(service, authorizer=app.state.approval_gate),
                    llm=app.state.llm_provider,
                    as_of=get_settings().investigation_as_of or datetime.now(UTC),
                    checkpointer=app.state.checkpointer,
                    approval_gate=app.state.approval_gate,
                )
                await runner._graph.aupdate_state(
                    {"configurable": {"thread_id": investigation_id}},
                    {"run_status": "running"},
                    as_node="retrieve_telemetry",
                )
            incomplete = await _post(client, investigation_id, "approve")
            assert incomplete == (409, None)
            stored = await app.state.investigation_store.get(investigation_id)
            assert stored is not None
            assert stored.status == "awaiting_approval"

            restarted = create_app()
            async with restarted.router.lifespan_context(restarted):
                other = ASGITransport(app=restarted)
                async with AsyncClient(transport=other, base_url="http://test") as second:
                    investigation_id = await _start(second)
                    current = await restarted.state.investigation_store.get(investigation_id)
                    assert current is not None and current.approval is not None
                    proposed = current.approval.proposal.get("idempotency_key")
                    key = proposed if isinstance(proposed, str) else ""
                    assert key
                    async with restarted.state.database.session_factory() as session:
                        service = IndustrialQueryService(session)
                        await service.create_work_order(
                            equipment_id="CNC-042",
                            title="Committed before the checkpoint",
                            description="Partial side effect",
                            priority="high",
                            idempotency_key=key,
                            source_investigation_id=investigation_id,
                        )
                    rejected = await _post(second, investigation_id, "reject")
                    assert rejected == (409, None)
                    approved = await _post(second, investigation_id, "approve")
                    assert approved == (200, "completed")
                    async with restarted.state.database.session_factory() as session:
                        count = await session.scalar(
                            select(func.count())
                            .select_from(WorkOrder)
                            .where(WorkOrder.idempotency_key == key)
                        )
                        row = await session.get(InvestigationRecord, UUID(investigation_id))
                    assert count == 1
                    assert row is not None
                    assert row.status == "completed"


def _is_pool_timeout(exc: BaseException) -> bool:
    if isinstance(exc, PoolTimeout) and "QueuePool" in str(exc):
        return True
    grouped = getattr(exc, "exceptions", None)
    if isinstance(grouped, tuple):
        return any(_is_pool_timeout(item) for item in grouped)
    return False


def _small_pool(monkeypatch: pytest.MonkeyPatch, size: str) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", size)
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DATABASE_POOL_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()
    monkeypatch.setenv("DATABASE_POOL_SIZE", size)
    monkeypatch.setenv("DATABASE_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DATABASE_POOL_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_nested_checkout_times_out_while_a_connection_is_held(
    require_postgres: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del require_postgres
    _small_pool(monkeypatch, "1")
    database = Database(get_settings())
    try:
        async with database.session_factory() as held:
            await held.execute(text("SELECT 1"))
            with pytest.raises(PoolTimeout, match="QueuePool"):
                async with database.session_factory() as nested:
                    await nested.execute(text("SELECT 1"))
        assert _checked_out(database) == 0
    finally:
        await database.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_nested_approval_times_out_on_a_one_connection_pool(
    durable_settings: None,
    seeded_plant: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del durable_settings, seeded_plant
    _small_pool(monkeypatch, "1")
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            response = await asyncio.wait_for(
                client.post(
                    "/api/v1/investigations",
                    headers=ENGINEER,
                    json={"request": "Investigate overheating on CNC-042"},
                ),
                timeout=8,
            )
            assert response.status_code == 500
            body = response.json()
            assert body["error"]["code"] == "tool_error"
            assert "search_documentation" in body["error"]["message"]
            assert _checked_out(app.state.database) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_held_lease_starves_another_investigation(
    durable_settings: None,
    seeded_plant: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pool of two admits one approval. The next decision is HTTP 503.

    Before admission control, this pause held the only spare connection and the
    second request raised QueuePool TimeoutError. That reproduction is recorded
    in the engineering history. The second request must not enter resume.
    """
    del durable_settings, seeded_plant
    _small_pool(monkeypatch, "2")
    app = create_app()
    started = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> InvestigationResult:
        started.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                first_id = await _start(client)
                second_id = await _start(client)
                pending = asyncio.create_task(_post(client, first_id, "approve"))
                await asyncio.wait_for(started.wait(), timeout=5)
                overloaded = await asyncio.wait_for(
                    client.post(
                        f"/api/v1/approvals/{second_id}/reject",
                        headers=MANAGER,
                        json={"decision": "reject"},
                    ),
                    timeout=8,
                )
                body = overloaded.json()
                assert overloaded.status_code == 503
                assert body["error"]["code"] == "approval_overloaded"
                assert body["error"]["message"] == "Approval processing is at capacity"
                assert app.state.database.approval_admission.in_use == 1
                release.set()
                winner = await pending
                stored = await app.state.investigation_store.get(second_id)
                assert winner == (200, "completed")
                assert stored is not None
                assert stored.status == "awaiting_approval"
                assert _checked_out(app.state.database) == 0
                assert app.state.database.approval_admission.in_use == 0
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]
