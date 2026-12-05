"""One approval decision may resume the investigation graph. The other receives 409."""

import asyncio

import pytest
from forgeflow.agent.models import (
    ApprovalDecision,
    EvidenceBundle,
    InvestigationPlan,
    InvestigationReport,
    InvestigationResult,
    PendingApproval,
)
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.app import create_app
from forgeflow.api.deps import get_industrial_service
from forgeflow.api.routes.investigations import _resume
from forgeflow.domain.seed.constants import DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.errors import ConflictError, NotFoundError
from forgeflow.security.accounts import principal_for_role
from forgeflow.services.investigations import MemoryInvestigationStore
from forgeflow.services.snapshot import InMemoryIndustrialReader
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request
from tests.conftest import auth_headers

MANAGER = auth_headers("maintenance_manager")
ENGINEER = auth_headers("engineer")


def _fake_reader() -> InMemoryIndustrialReader:
    return InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))


async def _start(client: AsyncClient) -> str:
    started = await client.post(
        "/api/v1/investigations",
        headers=ENGINEER,
        json={"request": "Investigate overheating on CNC-042"},
    )
    assert started.status_code == 200
    body = started.json()
    assert body["status"] == "awaiting_approval"
    return str(body["investigation_id"])


async def _post(client: AsyncClient, investigation_id: str, action: str) -> tuple[int, str | None]:
    response = await client.post(
        f"/api/v1/approvals/{investigation_id}/{action}",
        headers=MANAGER,
        json={"decision": action},
    )
    status = response.json().get("status")
    return response.status_code, status if isinstance(status, str) else None


@pytest.mark.asyncio
async def test_overlapping_approve_and_reject_resume_once() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    entered = 0
    started = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        nonlocal entered
        entered += 1
        started.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                first = asyncio.create_task(_post(client, investigation_id, "approve"))
                await asyncio.wait_for(started.wait(), timeout=2)
                second = await _post(client, investigation_id, "reject")
                release.set()
                winner = await first
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]

    assert entered == 1
    assert winner == (200, "completed")
    assert second == (409, None)
    assert len(fake._created_work_orders) == 1
    decided = [
        event
        for event in app.state.audit_log._events
        if event.event_type == "approval_decided" and event.investigation_id == investigation_id
    ]
    assert len(decided) == 1
    assert decided[0].details == {"decision": "approve"}
    stored = await app.state.investigation_store.get(investigation_id)
    assert stored is not None
    assert stored.status == "completed"
    assert stored.work_order is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_overlapping_identical_decisions_resume_once(action: str) -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    entered = 0
    started = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        nonlocal entered
        entered += 1
        started.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                first = asyncio.create_task(_post(client, investigation_id, action))
                await asyncio.wait_for(started.wait(), timeout=2)
                second = await _post(client, investigation_id, action)
                release.set()
                winner = await first
                replay = await _post(client, investigation_id, action)
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]

    expected = "completed" if action == "approve" else "rejected"
    assert entered == 1
    assert winner == (200, expected)
    assert second == (409, None)
    assert replay == (404, None)
    assert len(fake._created_work_orders) == (1 if action == "approve" else 0)


@pytest.mark.asyncio
async def test_repeated_overlap_keeps_a_single_outcome() -> None:
    failures: list[str] = []
    for index in range(50):
        app = create_app()
        fake = _fake_reader()

        def bind(reader: InMemoryIndustrialReader) -> object:
            def override() -> InMemoryIndustrialReader:
                return reader

            return override

        app.dependency_overrides[get_industrial_service] = bind(fake)
        entered = 0
        started = asyncio.Event()
        release = asyncio.Event()
        original = InvestigationRunner.resume

        async def paused(
            self: InvestigationRunner,
            investigation_id: str,
            decision: dict[str, object],
            _started: asyncio.Event = started,
            _release: asyncio.Event = release,
            _original: object = original,
        ):
            nonlocal entered
            entered += 1
            _started.set()
            await _release.wait()
            return await _original(self, investigation_id, decision)  # type: ignore[operator]

        InvestigationRunner.resume = paused  # type: ignore[method-assign]
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                async with app.router.lifespan_context(app):
                    investigation_id = await _start(client)
                    first = asyncio.create_task(_post(client, investigation_id, "approve"))
                    await asyncio.wait_for(started.wait(), timeout=2)
                    second = await _post(client, investigation_id, "reject")
                    release.set()
                    winner = await first
        finally:
            InvestigationRunner.resume = original  # type: ignore[method-assign]
        if entered != 1 or winner != (200, "completed") or second != (409, None):
            failures.append(f"{index}: entered={entered} winner={winner} second={second}")
        if len(fake._created_work_orders) != 1:
            failures.append(f"{index}: work_orders={len(fake._created_work_orders)}")
    assert failures == []


@pytest.mark.asyncio
async def test_unauthorized_decision_does_not_claim() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            denied = await client.post(
                f"/api/v1/approvals/{investigation_id}/approve",
                headers=ENGINEER,
                json={"decision": "approve"},
            )
            assert denied.status_code == 403
            assert app.state.investigation_store._claims == set()
            allowed = await _post(client, investigation_id, "approve")
            assert allowed == (200, "completed")


@pytest.mark.asyncio
async def test_failure_before_resume_releases_the_claim() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    original = InvestigationRunner.resume

    async def fail(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        del self, investigation_id, decision
        raise RuntimeError("resume did not start")

    InvestigationRunner.resume = fail  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                with pytest.raises(RuntimeError, match="resume did not start"):
                    await _post(client, investigation_id, "approve")
                assert app.state.investigation_store._claims == set()
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "awaiting_approval"
                InvestigationRunner.resume = original  # type: ignore[method-assign]
                retried = await _post(client, investigation_id, "approve")
                assert retried == (200, "completed")
                assert len(fake._created_work_orders) == 1
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_failure_after_resume_keeps_the_authoritative_outcome() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    original = InvestigationRunner.resume

    async def fail_after(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ):
        await original(self, investigation_id, decision)
        raise RuntimeError("resume finished but the caller failed")

    InvestigationRunner.resume = fail_after  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                with pytest.raises(RuntimeError, match="caller failed"):
                    await _post(client, investigation_id, "approve")
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "completed"
                assert stored.work_order is not None
                replay = await _post(client, investigation_id, "reject")
                assert replay == (404, None)
                assert len(fake._created_work_orders) == 1
                decided = [
                    event
                    for event in app.state.audit_log._events
                    if event.event_type == "approval_decided"
                ]
                assert len(decided) == 1
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_cancelled_resume_releases_the_claim() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            original = InvestigationRunner.resume

            async def cancelled(
                self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
            ):
                del self, investigation_id, decision
                raise asyncio.CancelledError()

            InvestigationRunner.resume = cancelled  # type: ignore[method-assign]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/",
                "raw_path": b"/",
                "query_string": b"",
                "headers": [],
                "client": ("127.0.0.1", 0),
                "server": ("test", 80),
                "app": app,
            }
            request = Request(scope)
            try:
                with pytest.raises(asyncio.CancelledError):
                    await _resume(
                        investigation_id,
                        request,
                        app.dependency_overrides[get_industrial_service](),
                        app.state.llm_provider,
                        principal_for_role("maintenance_manager"),
                        app.state.audit_log,
                        ApprovalDecision(decision="approve"),
                    )
            finally:
                InvestigationRunner.resume = original  # type: ignore[method-assign]
            assert app.state.investigation_store._claims == set()
            stored = await app.state.investigation_store.get(investigation_id)
            assert stored is not None
            assert stored.status == "awaiting_approval"
            retried = await _post(client, investigation_id, "reject")
            assert retried == (200, "rejected")


@pytest.mark.asyncio
async def test_finished_graph_is_not_resumed_when_the_row_is_still_pending() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    calls = 0
    original = InvestigationRunner.resume

    async def counting(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ):
        nonlocal calls
        calls += 1
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = counting  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                investigation_id = await _start(client)
                pending = await app.state.investigation_store.get(investigation_id)
                assert pending is not None
                first = await _post(client, investigation_id, "approve")
                assert first == (200, "completed")
                await app.state.investigation_store.put(pending)
                second = await _post(client, investigation_id, "reject")
                assert second == (200, "completed")
                assert calls == 1
                assert len(fake._created_work_orders) == 1
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "completed"
                assert stored.work_order is not None
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_distinct_investigations_are_not_serialized() -> None:
    store = MemoryInvestigationStore()

    def pending(investigation_id: str) -> InvestigationResult:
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

    await store.put(pending("one"))
    await store.put(pending("two"))
    first = await store.acquire_pending("one")
    second = await store.acquire_pending("two")
    with pytest.raises(ConflictError):
        await store.acquire_pending("one")
    await first.abort()
    await second.abort()
    again = await store.acquire_pending("one")
    await again.abort()
    missing = store.acquire_pending("missing")
    with pytest.raises(NotFoundError):
        await missing
