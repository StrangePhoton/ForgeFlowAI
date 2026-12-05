"""Review regressions for approval leases, attribution, and checkpoint recovery."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import forgeflow.api.routes.investigations as investigation_routes
import pytest
from forgeflow.agent.models import (
    ApprovalDecision,
    EvidenceBundle,
    InvestigationPlan,
    InvestigationReport,
    InvestigationResult,
    PendingApproval,
)
from forgeflow.agent.policies import ApprovalGate
from forgeflow.agent.providers.mock import MockLLMProvider
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.app import create_app
from forgeflow.api.deps import get_industrial_service
from forgeflow.domain.models import InvestigationRecord
from forgeflow.domain.seed.constants import DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.security.accounts import principal_for_role
from forgeflow.security.audit import AuditEvent
from forgeflow.services.investigations import PostgresInvestigationStore
from forgeflow.services.snapshot import InMemoryIndustrialReader
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.requests import Request
from tests.conftest import auth_headers


def _decision_audit(app: object, investigation_id: str) -> list[AuditEvent]:
    events = app.state.audit_log._events  # type: ignore[attr-defined]
    return [
        event
        for event in events
        if event.investigation_id == investigation_id
        and event.event_type in {"approval_decided", "approval_recovered", "work_order_created"}
    ]


def _fake_reader() -> InMemoryIndustrialReader:
    return InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))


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
            proposal={
                "tool": "create_work_order",
                "idempotency_key": f"investigation:{investigation_id}:create_work_order",
            },
        ),
    )


async def _start(client: AsyncClient) -> str:
    started = await client.post(
        "/api/v1/investigations",
        headers=auth_headers("engineer"),
        json={"request": "Investigate overheating on CNC-042"},
    )
    assert started.status_code == 200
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
        headers=headers if headers is not None else auth_headers("maintenance_manager"),
        json={"decision": action},
    )
    status = response.json().get("status")
    return response.status_code, status if isinstance(status, str) else None


class _EmptyScalars:
    def all(self) -> list[object]:
        return []


class _FakeResult:
    def __init__(self, row: InvestigationRecord | None) -> None:
        self._row = row

    def scalar_one_or_none(self) -> InvestigationRecord | None:
        return self._row


class _FakeSession:
    def __init__(
        self,
        row: InvestigationRecord | None = None,
        *,
        execute_error: BaseException | None = None,
        rollback_error: BaseException | None = None,
        commit_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self.row = row
        self.execute_error = execute_error
        self.rollback_error = rollback_error
        self.commit_error = commit_error
        self.close_error = close_error
        self.closed = False
        self.rolled_back = False
        self.committed = False
        self.added: list[object] = []

    async def begin(self) -> None:
        return None

    async def execute(self, statement: object) -> _FakeResult:
        del statement
        if self.execute_error is not None:
            raise self.execute_error
        return _FakeResult(self.row)

    def add(self, item: object) -> None:
        self.added.append(item)

    async def scalars(self, statement: object) -> "_EmptyScalars":
        del statement
        return _EmptyScalars()

    async def commit(self) -> None:
        if self.commit_error is not None:
            raise self.commit_error
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True
        if self.rollback_error is not None:
            raise self.rollback_error

    async def close(self) -> None:
        if self.close_error is not None:
            error = self.close_error
            self.close_error = None
            raise error
        self.closed = True


def _record(payload: dict[str, object]) -> InvestigationRecord:
    now = datetime.now(UTC)
    return InvestigationRecord(
        id=uuid4(),
        status="awaiting_approval",
        payload=payload,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_invalid_payload_closes_the_locked_session() -> None:
    session = _FakeSession(_record({}))
    store = PostgresInvestigationStore(lambda: session)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await store.acquire_pending(str(session.row.id))  # type: ignore[union-attr]
    assert session.closed
    assert session.rolled_back


@pytest.mark.asyncio
async def test_cancellation_during_acquire_closes_the_session() -> None:
    session = _FakeSession(execute_error=asyncio.CancelledError())
    store = PostgresInvestigationStore(lambda: session)  # type: ignore[arg-type]
    with pytest.raises(asyncio.CancelledError):
        await store.acquire_pending(str(uuid4()))
    assert session.closed
    assert session.rolled_back


@pytest.mark.asyncio
async def test_rollback_failure_still_closes_the_session() -> None:
    session = _FakeSession(_record(_pending(str(uuid4())).model_dump(mode="json")))
    store = PostgresInvestigationStore(lambda: session)  # type: ignore[arg-type]
    lease = await store.acquire_pending(str(session.row.id))  # type: ignore[union-attr]
    session.rollback_error = RuntimeError("rollback failed")
    await lease.abort()
    assert session.closed
    assert session.rolled_back


@pytest.mark.asyncio
async def test_commit_failure_does_not_leave_the_session_open() -> None:
    investigation_id = str(uuid4())
    session = _FakeSession(
        _record(_pending(investigation_id).model_dump(mode="json")),
        commit_error=RuntimeError("commit failed"),
    )
    store = PostgresInvestigationStore(lambda: session)  # type: ignore[arg-type]
    lease = await store.acquire_pending(investigation_id)
    event = AuditEvent(
        id=uuid4(),
        occurred_at=datetime.now(UTC),
        event_type="approval_decided",
        status="ok",
        investigation_id=investigation_id,
        details={"decision": "approve"},
    )
    finished = _pending(investigation_id).model_copy(
        update={"status": "rejected", "approval": None}
    )
    with pytest.raises(RuntimeError, match="commit failed"):
        await lease.complete(finished, [event])
    assert session.committed is False
    assert [item.event_type for item in session.added] == ["approval_decided"]
    await lease.abort()
    assert session.closed


@pytest.mark.asyncio
async def test_close_failure_is_retried_by_abort() -> None:
    investigation_id = str(uuid4())
    session = _FakeSession(
        _record(_pending(investigation_id).model_dump(mode="json")),
        close_error=RuntimeError("close failed"),
    )
    store = PostgresInvestigationStore(lambda: session)  # type: ignore[arg-type]
    lease = await store.acquire_pending(investigation_id)
    await lease.complete(
        _pending(investigation_id).model_copy(update={"status": "rejected", "approval": None})
    )
    assert session.committed
    assert session.closed is False
    await lease.abort()
    assert session.closed
    assert session.rolled_back is False


@pytest.mark.asyncio
async def test_running_checkpoint_is_not_a_completed_decision() -> None:
    reader = _fake_reader()
    gate = ApprovalGate()
    runner = InvestigationRunner(
        tools=build_tool_gateway(reader, authorizer=gate),
        llm=MockLLMProvider(),
        as_of=DEMO_CLOCK,
        approval_gate=gate,
    )
    started = await runner.run("Investigate overheating on CNC-042")
    assert started.investigation_id is not None
    config = {"configurable": {"thread_id": started.investigation_id}}
    waiting = await runner.checkpoint_view(started.investigation_id)
    assert waiting.kind == "resumable"
    assert await runner.committed_outcome(started.investigation_id) is None
    await runner._graph.aupdate_state(
        config, {"run_status": "running"}, as_node="retrieve_telemetry"
    )
    mid = await runner.checkpoint_view(started.investigation_id)
    assert mid.kind == "incomplete"
    assert mid.result is None
    assert await runner.committed_outcome(started.investigation_id) is None


@pytest.mark.asyncio
async def test_runner_construction_failure_releases_the_claim() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    original = build_tool_gateway

    def fail(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise RuntimeError("runner was not constructed")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            investigation_routes.build_tool_gateway = fail  # type: ignore[assignment]
            try:
                with pytest.raises(RuntimeError, match="runner was not constructed"):
                    await _post(client, investigation_id, "approve")
                assert app.state.investigation_store._claims == set()
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "awaiting_approval"
            finally:
                investigation_routes.build_tool_gateway = original  # type: ignore[assignment]
            retried = await _post(client, investigation_id, "approve")
            assert retried == (200, "completed")


@pytest.mark.asyncio
async def test_checkpoint_read_failure_releases_the_claim() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    original = InvestigationRunner.checkpoint_view

    async def fail(self: InvestigationRunner, investigation_id: str) -> object:
        del self, investigation_id
        raise RuntimeError("checkpoint unread")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            InvestigationRunner.checkpoint_view = fail  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="checkpoint unread"):
                    await _post(client, investigation_id, "approve")
                assert app.state.investigation_store._claims == set()
            finally:
                InvestigationRunner.checkpoint_view = original  # type: ignore[method-assign]
            retried = await _post(client, investigation_id, "reject")
            assert retried == (200, "rejected")


@pytest.mark.asyncio
async def test_recovery_read_failure_releases_the_claim() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    original_view = InvestigationRunner.checkpoint_view
    original_resume = InvestigationRunner.resume
    calls = 0

    async def flaky(self: InvestigationRunner, investigation_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise RuntimeError("recovery unread")
        return await original_view(self, investigation_id)

    async def fail(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        del self, investigation_id, decision
        raise RuntimeError("resume did not start")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            InvestigationRunner.checkpoint_view = flaky  # type: ignore[method-assign]
            InvestigationRunner.resume = fail  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="resume did not start"):
                    await _post(client, investigation_id, "approve")
                assert app.state.investigation_store._claims == set()
                stored = await app.state.investigation_store.get(investigation_id)
                assert stored is not None
                assert stored.status == "awaiting_approval"
            finally:
                InvestigationRunner.checkpoint_view = original_view  # type: ignore[method-assign]
                InvestigationRunner.resume = original_resume  # type: ignore[method-assign]
            retried = await _post(client, investigation_id, "approve")
            assert retried == (200, "completed")


@pytest.mark.asyncio
async def test_cancellation_during_recovery_releases_the_claim() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    original_view = InvestigationRunner.checkpoint_view
    original_resume = InvestigationRunner.resume
    calls = 0

    async def flaky(self: InvestigationRunner, investigation_id: str) -> object:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise asyncio.CancelledError()
        return await original_view(self, investigation_id)

    async def fail(self: InvestigationRunner, investigation_id: str, decision: dict[str, object]):
        del self, investigation_id, decision
        raise asyncio.CancelledError()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            InvestigationRunner.checkpoint_view = flaky  # type: ignore[method-assign]
            InvestigationRunner.resume = fail  # type: ignore[method-assign]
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
            try:
                with pytest.raises(asyncio.CancelledError):
                    await investigation_routes._resume(
                        investigation_id,
                        Request(scope),
                        app.dependency_overrides[get_industrial_service](),
                        app.state.llm_provider,
                        principal_for_role("maintenance_manager"),
                        app.state.audit_log,
                        ApprovalDecision(decision="approve"),
                    )
            finally:
                InvestigationRunner.checkpoint_view = original_view  # type: ignore[method-assign]
                InvestigationRunner.resume = original_resume  # type: ignore[method-assign]
            assert app.state.investigation_store._claims == set()
            stored = await app.state.investigation_store.get(investigation_id)
            assert stored is not None
            assert stored.status == "awaiting_approval"


@pytest.mark.asyncio
async def test_incomplete_checkpoint_is_not_stored_as_completed() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            runner = InvestigationRunner(
                tools=build_tool_gateway(fake, authorizer=app.state.approval_gate),
                llm=app.state.llm_provider,
                as_of=DEMO_CLOCK,
                checkpointer=app.state.checkpointer,
                approval_gate=app.state.approval_gate,
            )
            await runner._graph.aupdate_state(
                {"configurable": {"thread_id": investigation_id}},
                {"run_status": "running"},
                as_node="retrieve_telemetry",
            )
            decision = await _post(client, investigation_id, "approve")
            assert decision == (409, None)
            assert app.state.investigation_store._claims == set()
            stored = await app.state.investigation_store.get(investigation_id)
            assert stored is not None
            assert stored.status == "awaiting_approval"
            assert stored.work_order is None


@pytest.mark.asyncio
async def test_second_principal_does_not_inherit_the_decision() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            pending = await app.state.investigation_store.get(investigation_id)
            assert pending is not None
            first = await _post(client, investigation_id, "approve")
            assert first == (200, "completed")
            await app.state.investigation_store.put(pending)
            second = await _post(client, investigation_id, "reject", auth_headers("admin"))
            assert second == (200, "completed")
            decided = [
                event
                for event in app.state.audit_log._events
                if event.event_type == "approval_decided"
                and event.investigation_id == investigation_id
            ]
            created = [
                event
                for event in app.state.audit_log._events
                if event.event_type == "work_order_created"
                and event.investigation_id == investigation_id
            ]
            recovered = [
                event
                for event in app.state.audit_log._events
                if event.event_type == "approval_recovered"
                and event.investigation_id == investigation_id
            ]
            assert [event.username for event in decided] == ["manager"]
            assert [event.username for event in created] == ["manager"]
            assert len(recovered) == 1
            assert recovered[0].username is None
            assert recovered[0].actor_id is None
            assert recovered[0].request_id is None
            assert recovered[0].details["original_actor"] == "unknown"
            assert recovered[0].details["recovery_actor"] == "admin"
            assert recovered[0].details["decision"] == "approve"
            assert len(fake._created_work_orders) == 1


@pytest.mark.asyncio
async def test_reject_cannot_contradict_a_committed_work_order() -> None:
    app = create_app()
    fake = _fake_reader()
    app.dependency_overrides[get_industrial_service] = lambda: fake
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            await fake.create_work_order(
                equipment_id="CNC-042",
                title="Inspect coolant loop and restore flow",
                description="Already committed",
                priority="high",
                idempotency_key=f"investigation:{investigation_id}:create_work_order",
                source_investigation_id=investigation_id,
            )
            rejected = await _post(client, investigation_id, "reject")
            assert rejected == (409, None)
            stored = await app.state.investigation_store.get(investigation_id)
            assert stored is not None
            assert stored.status == "awaiting_approval"
            approved = await _post(client, investigation_id, "approve")
            assert approved == (200, "completed")
            assert len(fake._created_work_orders) == 1
            assert app.state.investigation_store._claims == set()


@pytest.mark.asyncio
async def test_audit_failure_after_persist_does_not_reassign_the_actor() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)

            async def fail(events: object) -> None:
                del events
                raise RuntimeError("audit down")

            app.state.audit_log.record_all = fail  # type: ignore[method-assign]
            with pytest.raises(RuntimeError, match="audit down"):
                await _post(client, investigation_id, "approve")
            stored = await app.state.investigation_store.get(investigation_id)
            assert stored is not None
            assert stored.status == "completed"
            assert stored.work_order is not None
            assert _decision_audit(app, investigation_id) == []
            replay = await _post(client, investigation_id, "reject", auth_headers("admin"))
            assert replay == (404, None)
            assert _decision_audit(app, investigation_id) == []


@pytest.mark.asyncio
async def test_approve_does_not_call_the_llm() -> None:
    app = create_app()
    app.dependency_overrides[get_industrial_service] = lambda: _fake_reader()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            investigation_id = await _start(client)
            calls = 0
            original = app.state.llm_provider.complete_structured

            async def counting(**kwargs: object) -> object:
                nonlocal calls
                calls += 1
                return await original(**kwargs)

            app.state.llm_provider.complete_structured = counting  # type: ignore[method-assign]
            approved = await _post(client, investigation_id, "approve")
            assert approved == (200, "completed")
            assert calls == 0
