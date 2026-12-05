"""Investigation HTTP store. Memory in tests; PostgreSQL for the Compose demo."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgeflow.agent.models import InvestigationResult, PendingApproval
from forgeflow.domain.models import ApprovalRequest, AuditEventRow, InvestigationRecord
from forgeflow.errors import ConflictError, NotFoundError
from forgeflow.security.audit import AuditEvent

_LOCK_NOT_AVAILABLE = "55P03"


class ApprovalLease(Protocol):
    """Exclusive right to finish one pending approval decision."""

    current: InvestigationResult
    stores_audit: bool

    async def complete(
        self,
        result: InvestigationResult,
        audit_events: Sequence[AuditEvent] = (),
    ) -> None: ...

    async def abort(self) -> None: ...


class InvestigationStore(Protocol):
    async def get(self, investigation_id: str) -> InvestigationResult | None: ...

    async def list_results(self) -> list[InvestigationResult]: ...

    async def put(self, result: InvestigationResult) -> None: ...

    async def pending_approvals(self) -> list[PendingApproval]: ...

    async def acquire_pending(self, investigation_id: str) -> ApprovalLease: ...


class _MemoryLease:
    stores_audit: bool = False

    def __init__(self, store: "MemoryInvestigationStore", current: InvestigationResult) -> None:
        self._store = store
        self.current = current
        self._open = True

    async def complete(
        self,
        result: InvestigationResult,
        audit_events: Sequence[AuditEvent] = (),
    ) -> None:
        del audit_events
        if not self._open:
            return
        await self._store.put(result)
        self._release_claim()

    async def abort(self) -> None:
        if not self._open:
            return
        self._release_claim()

    def _release_claim(self) -> None:
        self._open = False
        self._store._claims.discard(self.current.investigation_id or "")


class MemoryInvestigationStore:
    """Process-local approval claims. A second process does not see these claims."""

    def __init__(self) -> None:
        self._items: dict[str, InvestigationResult] = {}
        self._order: list[str] = []
        self._claims: set[str] = set()

    async def get(self, investigation_id: str) -> InvestigationResult | None:
        return self._items.get(investigation_id)

    async def list_results(self) -> list[InvestigationResult]:
        return [self._items[key] for key in reversed(self._order) if key in self._items]

    async def put(self, result: InvestigationResult) -> None:
        investigation_id = result.investigation_id
        if not investigation_id:
            return
        if investigation_id not in self._items:
            self._order.append(investigation_id)
        self._items[investigation_id] = result

    async def pending_approvals(self) -> list[PendingApproval]:
        pending: list[PendingApproval] = []
        for item in await self.list_results():
            if item.status == "awaiting_approval" and item.approval is not None:
                pending.append(item.approval)
        return pending

    async def acquire_pending(self, investigation_id: str) -> _MemoryLease:
        current = self._items.get(investigation_id)
        if current is None:
            raise NotFoundError(f"No pending approval for {investigation_id}")
        if investigation_id in self._claims:
            raise ConflictError(f"Approval decision for {investigation_id} is already in progress")
        if current.status != "awaiting_approval":
            raise NotFoundError(f"No pending approval for {investigation_id}")
        self._claims.add(investigation_id)
        return _MemoryLease(self, current)


class _PostgresLease:
    """Row lock held until commit or rollback. Audit rows share that transaction."""

    stores_audit: bool = True

    def __init__(
        self,
        session: AsyncSession,
        row: InvestigationRecord,
        current: InvestigationResult,
    ) -> None:
        self._session = session
        self._row = row
        self.current = current
        self._open = True
        self._committed = False
        self._closed = False

    async def complete(
        self,
        result: InvestigationResult,
        audit_events: Sequence[AuditEvent] = (),
    ) -> None:
        if not self._open:
            return
        now = datetime.now(UTC)
        self._row.status = result.status
        self._row.payload = result.model_dump(mode="json")
        self._row.updated_at = now
        await _sync_approval_row(self._session, self._row.id, result, now)
        for event in audit_events:
            self._session.add(_audit_row(event))
        await self._session.commit()
        self._committed = True
        self._open = False
        await self._close_session()

    async def abort(self) -> None:
        if self._closed:
            return
        self._open = False
        if not self._committed:
            try:
                await self._session.rollback()
            except BaseException:
                pass
        await self._close_session()

    async def _close_session(self) -> None:
        if self._closed:
            return
        try:
            await self._session.close()
        except BaseException:
            return
        self._closed = True


class PostgresInvestigationStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get(self, investigation_id: str) -> InvestigationResult | None:
        parsed = _as_uuid(investigation_id)
        if parsed is None:
            return None
        async with self._session_factory() as session:
            row = await session.get(InvestigationRecord, parsed)
            if row is None:
                return None
            return InvestigationResult.model_validate(row.payload)

    async def list_results(self) -> list[InvestigationResult]:
        async with self._session_factory() as session:
            stmt = select(InvestigationRecord).order_by(InvestigationRecord.updated_at.desc())
            rows = (await session.scalars(stmt)).all()
            return [InvestigationResult.model_validate(row.payload) for row in rows]

    async def put(self, result: InvestigationResult) -> None:
        investigation_id = result.investigation_id
        parsed = _as_uuid(investigation_id or "")
        if parsed is None:
            return
        now = datetime.now(UTC)
        payload = result.model_dump(mode="json")
        async with self._session_factory() as session:
            row = await session.get(InvestigationRecord, parsed)
            if row is None:
                session.add(
                    InvestigationRecord(
                        id=parsed,
                        status=result.status,
                        payload=payload,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                row.status = result.status
                row.payload = payload
                row.updated_at = now
            await _sync_approval_row(session, parsed, result, now)
            await session.commit()

    async def acquire_pending(self, investigation_id: str) -> _PostgresLease:
        parsed = _as_uuid(investigation_id)
        if parsed is None:
            raise NotFoundError(f"No pending approval for {investigation_id}")
        session = self._session_factory()
        owned = True
        try:
            try:
                await session.begin()
                stmt = (
                    select(InvestigationRecord)
                    .where(InvestigationRecord.id == parsed)
                    .with_for_update(nowait=True)
                )
                row = (await session.execute(stmt)).scalar_one_or_none()
            except DBAPIError as exc:
                if _is_lock_not_available(exc):
                    raise ConflictError(
                        f"Approval decision for {investigation_id} is already in progress"
                    ) from exc
                raise
            if row is None:
                raise NotFoundError(f"No pending approval for {investigation_id}")
            current = InvestigationResult.model_validate(row.payload)
            if current.status != "awaiting_approval":
                raise NotFoundError(f"No pending approval for {investigation_id}")
            owned = False
            return _PostgresLease(session, row, current)
        finally:
            if owned:
                await _close_quietly(session)

    async def pending_approvals(self) -> list[PendingApproval]:
        pending: list[PendingApproval] = []
        for item in await self.list_results():
            if item.status == "awaiting_approval" and item.approval is not None:
                pending.append(item.approval)
        return pending


def _is_lock_not_available(exc: DBAPIError) -> bool:
    origin = exc.orig
    sqlstate = getattr(origin, "sqlstate", None) or getattr(origin, "pgcode", None)
    return sqlstate == _LOCK_NOT_AVAILABLE


async def _close_quietly(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except BaseException:
        pass
    try:
        await session.close()
    except BaseException:
        pass


def _audit_row(event: AuditEvent) -> AuditEventRow:
    return AuditEventRow(
        id=event.id,
        occurred_at=event.occurred_at,
        event_type=event.event_type,
        status=event.status,
        username=event.username,
        role=event.role,
        actor_id=event.actor_id,
        tool_name=event.tool_name,
        resource_type=event.resource_type,
        resource_id=event.resource_id,
        request_id=event.request_id,
        investigation_id=event.investigation_id,
        details=dict(event.details),
    )


def _as_uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except (TypeError, ValueError):
        return None


async def _sync_approval_row(
    session: AsyncSession,
    investigation_id: UUID,
    result: InvestigationResult,
    now: datetime,
) -> None:
    stmt = select(ApprovalRequest).where(ApprovalRequest.investigation_id == investigation_id)
    rows = (await session.scalars(stmt)).all()
    if result.status == "awaiting_approval" and result.approval is not None:
        proposal = dict(result.approval.proposal)
        if rows:
            current = rows[0]
            current.status = "pending"
            current.proposal = proposal
            current.tool_name = result.approval.tool_name
            current.resolved_at = None
            current.resolution = None
            return
        session.add(
            ApprovalRequest(
                investigation_id=investigation_id,
                thread_id=str(investigation_id),
                tool_name=result.approval.tool_name,
                proposal=proposal,
                status="pending",
                created_at=now,
            )
        )
        return
    resolution_status = "approved" if result.work_order is not None else result.status
    for row in rows:
        if row.status != "pending":
            continue
        row.status = resolution_status
        row.resolved_at = now
        row.resolution = {"status": result.status}
