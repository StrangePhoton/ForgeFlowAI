"""PostgreSQL row locks serialize approval claims across sessions."""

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
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.domain.models import InvestigationRecord
from forgeflow.errors import ConflictError, NotFoundError
from forgeflow.services.investigations import PostgresInvestigationStore
from tests.integration.conftest import apply_migrations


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


@pytest.mark.integration
@pytest.mark.asyncio
async def test_row_lock_rejects_a_second_session_and_releases_on_abort(
    require_postgres: None,
) -> None:
    del require_postgres
    apply_migrations()
    database = Database(get_settings())
    investigation_id = str(uuid4())
    other_id = str(uuid4())
    try:
        await _insert(database, investigation_id)
        await _insert(database, other_id)
        first_store = PostgresInvestigationStore(database.session_factory)
        second_store = PostgresInvestigationStore(database.session_factory)
        held = await first_store.acquire_pending(investigation_id)
        other = await second_store.acquire_pending(other_id)
        with pytest.raises(ConflictError):
            await second_store.acquire_pending(investigation_id)
        await held.abort()
        await other.abort()
        again = await second_store.acquire_pending(investigation_id)
        finished = _pending(investigation_id).model_copy(
            update={"status": "rejected", "approval": None}
        )
        await again.complete(finished)
        with pytest.raises(NotFoundError):
            await first_store.acquire_pending(investigation_id)
        stored = await first_store.get(investigation_id)
        assert stored is not None
        assert stored.status == "rejected"
    finally:
        await database.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_overlapping_claims_conflict_fifty_times(require_postgres: None) -> None:
    del require_postgres
    apply_migrations()
    database = Database(get_settings())
    investigation_id = str(uuid4())
    failures: list[str] = []
    try:
        await _insert(database, investigation_id)
        for index in range(50):
            left = PostgresInvestigationStore(database.session_factory)
            right = PostgresInvestigationStore(database.session_factory)
            started = asyncio.Event()
            release = asyncio.Event()

            async def hold(
                store: PostgresInvestigationStore = left,
                ready: asyncio.Event = started,
                done: asyncio.Event = release,
            ) -> None:
                lease = await store.acquire_pending(investigation_id)
                ready.set()
                await done.wait()
                await lease.abort()

            async def contend(
                store: PostgresInvestigationStore = right,
                ready: asyncio.Event = started,
            ) -> None:
                await ready.wait()
                with pytest.raises(ConflictError):
                    await store.acquire_pending(investigation_id)

            try:
                holder = asyncio.create_task(hold())
                await asyncio.wait_for(started.wait(), timeout=2)
                await contend()
                release.set()
                await holder
            except Exception as exc:
                release.set()
                failures.append(f"{index}: {exc!r}")
        assert failures == []
    finally:
        await database.dispose()
