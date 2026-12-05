"""Admission release, reject overload, and mixed-pool limits."""

import asyncio
from uuid import UUID

import pytest
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.app import create_app
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.domain.models import AuditEventRow, InvestigationRecord, WorkOrder
from forgeflow.services.industrial import IndustrialQueryService
from forgeflow.services.investigations import _PostgresLease
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from tests.conftest import auth_headers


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
        headers=auth_headers("engineer"),
        json={"request": "Investigate overheating on CNC-042"},
    )
    assert started.status_code == 200, started.text
    return str(started.json()["investigation_id"])


async def _post(
    client: AsyncClient, investigation_id: str, decision: str
) -> tuple[int, str | None, str | None]:
    response = await client.post(
        f"/api/v1/approvals/{investigation_id}/{decision}",
        headers=auth_headers("maintenance_manager"),
        json={"decision": decision},
    )
    payload = response.json()
    status = payload.get("status")
    code = payload.get("error", {}).get("code") if isinstance(payload.get("error"), dict) else None
    return response.status_code, status if isinstance(status, str) else None, code


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reject_overload_has_no_decision_side_effects(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    arrived = 0
    overloads = 0
    ready = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume
    width = 8

    def mark() -> None:
        if arrived >= 7 and overloads >= 1:
            ready.set()

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        nonlocal arrived
        arrived += 1
        mark()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                started = [await _start(client) for _ in range(width)]

                async def reject(investigation_id: str) -> tuple[int, str | None, str | None]:
                    nonlocal overloads
                    outcome = await _post(client, investigation_id, "reject")
                    if outcome[0] == 503:
                        overloads += 1
                        mark()
                    return outcome

                tasks = [asyncio.create_task(reject(item)) for item in started]
                await asyncio.wait_for(ready.wait(), timeout=60)
                assert arrived == 7
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
                assert results.count((200, "rejected", None)) == 7
                assert results.count((503, None, "approval_overloaded")) == 1
                async with app.state.database.session_factory() as session:
                    orders = await session.scalar(
                        select(func.count())
                        .select_from(WorkOrder)
                        .where(
                            WorkOrder.source_investigation_id.in_([UUID(item) for item in started])
                        )
                    )
                    decided = await session.scalar(
                        select(func.count())
                        .select_from(AuditEventRow)
                        .where(
                            AuditEventRow.investigation_id.in_(started),
                            AuditEventRow.event_type == "approval_decided",
                        )
                    )
                    rows = (
                        await session.scalars(
                            select(InvestigationRecord).where(
                                InvestigationRecord.id.in_([UUID(item) for item in started])
                            )
                        )
                    ).all()
                assert orders == 0
                assert decided == 7
                statuses = {str(row.id): row.status for row in rows}
                for investigation_id, outcome in zip(started, results, strict=True):
                    if outcome[0] == 200:
                        assert statuses[investigation_id] == "rejected"
                    else:
                        assert statuses[investigation_id] == "awaiting_approval"
                assert app.state.database.approval_admission.in_use == 0
                assert _checked_out(app.state.database) == 0
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_approve_and_reject_together_respect_the_same_limiter(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            started = [await _start(client) for _ in range(6)]
            tasks = [
                asyncio.create_task(_post(client, investigation_id, decision))
                for investigation_id, decision in zip(
                    started,
                    ["approve", "reject", "approve", "reject", "approve", "reject"],
                    strict=True,
                )
            ]
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
            assert [item[0] for item in results] == [200, 200, 200, 200, 200, 200]
            assert app.state.database.approval_admission.in_use == 0
            assert _checked_out(app.state.database) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_capacity_is_restored_after_overload(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    arrived = 0
    overloads = 0
    ready = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    def mark() -> None:
        if arrived >= 7 and overloads >= 1:
            ready.set()

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        nonlocal arrived
        arrived += 1
        mark()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                started = [await _start(client) for _ in range(8)]

                async def approve(investigation_id: str) -> tuple[int, str | None, str | None]:
                    nonlocal overloads
                    outcome = await _post(client, investigation_id, "approve")
                    if outcome[0] == 503:
                        overloads += 1
                        mark()
                    return outcome

                tasks = [
                    asyncio.create_task(approve(investigation_id)) for investigation_id in started
                ]
                await asyncio.wait_for(ready.wait(), timeout=60)
                assert arrived == 7
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
                assert results.count((200, "completed", None)) == 7
                assert results.count((503, None, "approval_overloaded")) == 1
                assert app.state.database.approval_admission.in_use == 0
                InvestigationRunner.resume = original  # type: ignore[method-assign]
                follow = await _start(client)
                restored = await _post(client, follow, "approve")
                assert restored == (200, "completed", None)
                assert app.state.database.approval_admission.in_use == 0
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_authentication_precedes_overload(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    ready = asyncio.Event()
    release = asyncio.Event()
    arrived = 0
    original = InvestigationRunner.resume

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        nonlocal arrived
        arrived += 1
        if arrived == 7:
            ready.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                started = [await _start(client) for _ in range(7)]
                tasks = [
                    asyncio.create_task(_post(client, investigation_id, "approve"))
                    for investigation_id in started
                ]
                await asyncio.wait_for(ready.wait(), timeout=60)
                anonymous = await client.post(
                    f"/api/v1/approvals/{started[0]}/approve",
                    json={"decision": "approve"},
                )
                forbidden = await client.post(
                    f"/api/v1/approvals/{started[0]}/reject",
                    headers=auth_headers("engineer"),
                    json={"decision": "reject"},
                )
                assert anonymous.status_code == 401
                assert anonymous.json()["error"]["code"] == "unauthenticated"
                assert forbidden.status_code == 403
                assert forbidden.json()["error"]["code"] == "forbidden"
                assert app.state.database.approval_admission.in_use == 7
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
                assert app.state.database.approval_admission.in_use == 0
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cancellation_during_resume_releases_admission(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    entered = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        del self, investigation_id, decision
        entered.set()
        raise asyncio.CancelledError()

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                try:
                    await _post(client, investigation_id, "approve")
                except (asyncio.CancelledError, BaseExceptionGroup, RuntimeError):
                    pass
                assert entered.is_set()
                assert app.state.database.approval_admission.in_use == 0
                assert _checked_out(app.state.database) == 0
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "awaiting_approval"
                InvestigationRunner.resume = original  # type: ignore[method-assign]
                completed = await _post(client, investigation_id, "approve")
                assert completed == (200, "completed", None)
                assert app.state.database.approval_admission.in_use == 0
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cancellation_before_the_request_takes_no_permit(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    gate = asyncio.Event()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)

            async def later() -> tuple[int, str | None, str | None]:
                await gate.wait()
                return await _post(client, investigation_id, "approve")

            task = asyncio.create_task(later())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert app.state.database.approval_admission.in_use == 0
            completed = await _post(client, investigation_id, "approve")
            assert completed == (200, "completed", None)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_tool_failure_releases_admission(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    original = IndustrialQueryService.create_work_order

    async def fail(self: IndustrialQueryService, **kwargs: object) -> object:
        del self, kwargs
        raise RuntimeError("tool failed")

    IndustrialQueryService.create_work_order = fail  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                failed = await _post(client, investigation_id, "approve")
                assert failed[0] == 500
                assert app.state.database.approval_admission.in_use == 0
                assert _checked_out(app.state.database) == 0
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "awaiting_approval"
                IndustrialQueryService.create_work_order = original  # type: ignore[method-assign]
                retry = await _post(client, investigation_id, "approve")
                assert retry[0] != 503
                assert app.state.database.approval_admission.in_use == 0
    finally:
        IndustrialQueryService.create_work_order = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_transaction_failure_releases_admission(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    original = _PostgresLease.complete

    async def fail(self: _PostgresLease, result: object, audit_events: object = ()) -> None:
        del self, result, audit_events
        raise RuntimeError("commit failed")

    _PostgresLease.complete = fail  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                try:
                    failed = await _post(client, investigation_id, "reject")
                except RuntimeError:
                    failed = (500, None, None)
                assert failed[0] == 500
                assert app.state.database.approval_admission.in_use == 0
                assert _checked_out(app.state.database) == 0
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "awaiting_approval"
    finally:
        _PostgresLease.complete = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reads_and_investigation_create_still_run_beside_admitted_approvals(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    """Headroom remains for other handlers. Admission does not cover them."""
    del durable_settings, seeded_plant
    app = create_app()
    ready = asyncio.Event()
    release = asyncio.Event()
    arrived = 0
    original = InvestigationRunner.resume

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        nonlocal arrived
        arrived += 1
        if arrived == 7:
            ready.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                started = [await _start(client) for _ in range(7)]
                tasks = [
                    asyncio.create_task(_post(client, investigation_id, "approve"))
                    for investigation_id in started
                ]
                await asyncio.wait_for(ready.wait(), timeout=60)
                created = await client.post(
                    "/api/v1/investigations",
                    headers=auth_headers("engineer"),
                    json={"request": "Investigate overheating on CNC-042"},
                )
                listed = await client.get("/api/v1/equipment", headers=auth_headers("engineer"))
                assert created.status_code == 200
                assert listed.status_code == 200
                assert app.state.database.approval_admission.in_use == 7
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
                assert all(item == (200, "completed", None) for item in results)
                assert _checked_out(app.state.database) == 0
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unrelated_checkouts_can_still_exhaust_the_pool(
    durable_settings: None,
    seeded_plant: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admission does not stop other sessions from taking the leftover slots."""
    del durable_settings, seeded_plant
    monkeypatch.setenv("MCP_TOOL_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()
    app = create_app()
    ready = asyncio.Event()
    release = asyncio.Event()
    arrived = 0
    original = InvestigationRunner.resume

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        nonlocal arrived
        arrived += 1
        if arrived == 7:
            ready.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    held: list[object] = []
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                started = [await _start(client) for _ in range(7)]
                tasks = [
                    asyncio.create_task(_post(client, investigation_id, "approve"))
                    for investigation_id in started
                ]
                await asyncio.wait_for(ready.wait(), timeout=60)
                database = app.state.database
                while _checked_out(database) < 15:
                    session = database.session_factory()
                    await session.execute(text("SELECT 1"))
                    held.append(session)
                assert _checked_out(database) == 15
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)
                assert all(item[0] == 504 for item in results)
                assert all(item[2] == "tool_timeout" for item in results)
                for session in held:
                    await session.close()
                held.clear()
                assert database.approval_admission.in_use == 0
                assert _checked_out(database) == 0
                rows = []
                async with database.session_factory() as session:
                    rows.extend(
                        (
                            await session.scalars(
                                select(InvestigationRecord).where(
                                    InvestigationRecord.id.in_([UUID(item) for item in started])
                                )
                            )
                        ).all()
                    )
                assert {row.status for row in rows} == {"awaiting_approval"}
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]
        for session in held:
            await session.close()
