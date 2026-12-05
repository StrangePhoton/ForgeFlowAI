"""HTTP approval concurrency against PostgreSQL.

`seeded_plant` calls `persist_plant(reset=True)`. Run these tests only with
DATABASE_URL pointed at a disposable database, never at the Compose volume.
"""

import asyncio

import pytest
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.app import create_app
from forgeflow.config import get_settings
from httpx import ASGITransport, AsyncClient
from tests.conftest import auth_headers

MANAGER = auth_headers("maintenance_manager")
ENGINEER = auth_headers("engineer")
ADMIN = auth_headers("admin")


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


async def _post(client: AsyncClient, investigation_id: str, action: str) -> tuple[int, str | None]:
    response = await client.post(
        f"/api/v1/approvals/{investigation_id}/{action}",
        headers=MANAGER,
        json={"decision": action},
    )
    status = response.json().get("status")
    return response.status_code, status if isinstance(status, str) else None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_http_approve_and_reject_use_one_resume(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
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
                await asyncio.wait_for(started.wait(), timeout=5)
                second = await _post(client, investigation_id, "reject")
                release.set()
                winner = await first
                audit = await client.get("/api/v1/audit", headers=ADMIN)
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]

    assert entered == 1
    assert winner == (200, "completed")
    assert second == (409, None)
    decided = [
        event
        for event in audit.json()
        if event["event_type"] == "approval_decided"
        and event["investigation_id"] == investigation_id
    ]
    assert len(decided) == 1
    assert decided[0]["username"] == "manager"
    assert decided[0]["details"]["decision"] == "approve"


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_http_identical_decisions_conflict_then_replay_404(
    durable_settings: None,
    seeded_plant: object,
    action: str,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    started = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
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
                await asyncio.wait_for(started.wait(), timeout=5)
                second = await _post(client, investigation_id, action)
                release.set()
                winner = await first
                replay = await _post(client, investigation_id, action)
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]

    expected = "completed" if action == "approve" else "rejected"
    assert winner == (200, expected)
    assert second == (409, None)
    assert replay == (404, None)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_http_distinct_investigations_are_not_blocked(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    app = create_app()
    held = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        if not held.is_set():
            held.set()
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
                await asyncio.wait_for(held.wait(), timeout=5)
                other = await _post(client, second_id, "reject")
                release.set()
                first = await pending
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]

    assert first == (200, "completed")
    assert other == (200, "rejected")
    assert first_id != second_id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_app_instances_conflict_on_one_row(
    durable_settings: None,
    seeded_plant: object,
) -> None:
    del durable_settings, seeded_plant
    first_app = create_app()
    second_app = create_app()
    started = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    async def paused(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        started.set()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        first_transport = ASGITransport(app=first_app)
        second_transport = ASGITransport(app=second_app)
        async with AsyncClient(transport=first_transport, base_url="http://test") as left:
            async with AsyncClient(transport=second_transport, base_url="http://test") as right:
                async with first_app.router.lifespan_context(first_app):
                    async with second_app.router.lifespan_context(second_app):
                        investigation_id = await _start(left)
                        pending = asyncio.create_task(_post(left, investigation_id, "approve"))
                        await asyncio.wait_for(started.wait(), timeout=5)
                        loser = await _post(right, investigation_id, "reject")
                        release.set()
                        winner = await pending
                        assert (
                            first_app.state.database.approval_admission
                            is not second_app.state.database.approval_admission
                        )
                        assert first_app.state.database.approval_admission.in_use == 0
                        assert second_app.state.database.approval_admission.in_use == 0
    finally:
        InvestigationRunner.resume = original  # type: ignore[method-assign]

    assert winner == (200, "completed")
    assert loser == (409, None)
