"""Default-pool approval admission. The historical full-pool 504 is no longer the result."""

import asyncio
from uuid import UUID

import pytest
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.app import create_app
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.domain.models import AuditEventRow, InvestigationRecord, WorkOrder
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import TimeoutError as PoolTimeout
from tests.conftest import auth_headers

MANAGER = auth_headers("maintenance_manager")
ENGINEER = auth_headers("engineer")


def _checked_out(database: Database) -> int:
    return int(database.engine.pool.checkedout())


def _is_pool_timeout(exc: BaseException) -> bool:
    if isinstance(exc, PoolTimeout) and "QueuePool" in str(exc):
        return True
    grouped = getattr(exc, "exceptions", None)
    if isinstance(grouped, tuple):
        return any(_is_pool_timeout(item) for item in grouped)
    return False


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
    return str(started.json()["investigation_id"])


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("width", [1, 5, 7, 8, 14, 15, 16, 30])
async def test_default_pool_approvals_stop_at_admission(
    durable_settings: None,
    seeded_plant: object,
    width: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Hold every admitted resume, and require excess decisions to return 503."""
    del durable_settings, seeded_plant
    settings = get_settings()
    assert settings.database_pool_size == 5
    assert settings.database_max_overflow == 10
    assert settings.database_pool_timeout_seconds == 30
    app = create_app()
    arrived = 0
    overloads = 0
    peak = 0
    expected_entered = 0
    expected_overloads = 0
    ready = asyncio.Event()
    release = asyncio.Event()
    original = InvestigationRunner.resume

    def _mark_ready() -> None:
        if arrived >= expected_entered and overloads >= expected_overloads:
            ready.set()

    async def paused(
        self: InvestigationRunner, investigation_id: str, decision: dict[str, object]
    ) -> object:
        nonlocal arrived, peak
        arrived += 1
        peak = max(peak, _checked_out(app.state.database))
        _mark_ready()
        await release.wait()
        return await original(self, investigation_id, decision)

    InvestigationRunner.resume = paused  # type: ignore[method-assign]
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                limit = app.state.database.approval_admission.limit
                assert limit == 7
                expected_entered = min(width, limit)
                expected_overloads = width - expected_entered
                started_ids = [await _start(client) for _ in range(width)]

                async def approve(investigation_id: str) -> tuple[int, str | None]:
                    nonlocal overloads
                    response = await client.post(
                        f"/api/v1/approvals/{investigation_id}/approve",
                        headers=MANAGER,
                        json={"decision": "approve"},
                    )
                    if response.status_code == 503:
                        overloads += 1
                        _mark_ready()
                    status = response.json().get("status")
                    return response.status_code, status if isinstance(status, str) else None

                tasks = [
                    asyncio.create_task(approve(investigation_id))
                    for investigation_id in started_ids
                ]
                await asyncio.wait_for(ready.wait(), timeout=60)
                peak = max(peak, _checked_out(app.state.database))
                release.set()
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=60,
                )
                successes = [item for item in results if item == (200, "completed")]
                overload_results = [
                    item for item in results if isinstance(item, tuple) and item[0] == 503
                ]
                conflicts = [item for item in results if isinstance(item, tuple) and item[0] == 409]
                tool_timeouts = [
                    item for item in results if isinstance(item, tuple) and item[0] == 504
                ]
                unexpected = [
                    item for item in results if isinstance(item, tuple) and item[0] == 500
                ]
                timeouts = [
                    item
                    for item in results
                    if isinstance(item, BaseException) and _is_pool_timeout(item)
                ]
                other = [
                    item
                    for item in results
                    if item not in successes
                    and item not in overload_results
                    and item not in conflicts
                    and item not in tool_timeouts
                    and item not in unexpected
                    and not (isinstance(item, BaseException) and _is_pool_timeout(item))
                ]
                async with app.state.database.session_factory() as session:
                    rows = (
                        await session.scalars(
                            select(InvestigationRecord).where(
                                InvestigationRecord.id.in_([UUID(value) for value in started_ids])
                            )
                        )
                    ).all()
                    order_count = await session.scalar(
                        select(func.count())
                        .select_from(WorkOrder)
                        .where(
                            WorkOrder.source_investigation_id.in_(
                                [UUID(value) for value in started_ids]
                            )
                        )
                    )
                    decided = await session.scalar(
                        select(func.count())
                        .select_from(AuditEventRow)
                        .where(
                            AuditEventRow.investigation_id.in_(started_ids),
                            AuditEventRow.event_type == "approval_decided",
                        )
                    )
                by_id = {str(row.id): row.status for row in rows}
                remaining = _checked_out(app.state.database)
                in_use = app.state.database.approval_admission.in_use
                with capsys.disabled():
                    print(
                        f"POOL width={width} entered={arrived} peak={peak} "
                        f"ok={len(successes)} overload={len(overload_results)} "
                        f"conflict={len(conflicts)} tool_timeout={len(tool_timeouts)} "
                        f"pool_timeout={len(timeouts)} http_500={len(unexpected)} "
                        f"other={len(other)} orders={order_count} decided={decided} "
                        f"checked_out_after={remaining} in_use={in_use}"
                    )
                assert arrived == expected_entered
                assert len(successes) == expected_entered
                assert len(overload_results) == expected_overloads
                assert conflicts == []
                assert tool_timeouts == []
                assert unexpected == []
                assert timeouts == []
                assert other == []
                assert decided == len(successes)
                assert order_count == len(successes)
                assert remaining == 0
                assert in_use == 0
                for investigation_id, outcome in zip(started_ids, results, strict=True):
                    if outcome == (200, "completed"):
                        assert by_id[investigation_id] == "completed"
                    else:
                        assert outcome == (503, None)
                        assert by_id[investigation_id] == "awaiting_approval"
    finally:
        release.set()
        InvestigationRunner.resume = original  # type: ignore[method-assign]
