"""Investigation workflow and human-approval endpoints."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from fastapi import APIRouter, Request

from forgeflow.agent.models import (
    ApprovalDecision,
    InvestigationRequest,
    InvestigationResult,
    PendingApproval,
)
from forgeflow.agent.policies import ApprovalGate
from forgeflow.agent.providers.base import LLMProvider
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.api.deps import (
    AuditLogDep,
    IndustrialServiceDep,
    LLMProviderDep,
    NeedApprovalDecide,
    NeedApprovalRead,
    NeedInvestigationCreate,
    NeedInvestigationRead,
)
from forgeflow.approval_admission import ApprovalPermit
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.errors import ConflictError, NotFoundError, ToolAuthorizationError
from forgeflow.lakehouse.catalog import DataProductCatalog
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.observability.logging import get_request_id
from forgeflow.retrieval.search.hits import DocumentSearcher
from forgeflow.security.audit import AuditEvent, AuditLog, PostgresAuditLog
from forgeflow.security.principal import Principal
from forgeflow.security.tool_authz import CompositeAuthorizer, RoleToolAuthorizer
from forgeflow.services.investigations import (
    ApprovalLease,
    InvestigationStore,
    MemoryInvestigationStore,
    PostgresInvestigationStore,
)

router = APIRouter(tags=["investigations"])


@router.post("/investigations", response_model=InvestigationResult)
async def create_investigation(
    body: InvestigationRequest,
    request: Request,
    service: IndustrialServiceDep,
    llm: LLMProviderDep,
    audit: AuditLogDep,
    principal: NeedInvestigationCreate,
) -> InvestigationResult:
    runner = _runner(request, service, llm, principal)
    result = await runner.run(body.request)
    await _store(request).put(result)
    await audit.record(
        "investigation_started",
        username=principal.username,
        role=principal.role,
        actor_id=principal.user_id,
        request_id=get_request_id(),
        investigation_id=result.investigation_id,
        resource_type="investigation",
        resource_id=result.investigation_id,
        details={"status": result.status},
    )
    if result.status == "awaiting_approval":
        await audit.record(
            "approval_requested",
            username=principal.username,
            role=principal.role,
            actor_id=principal.user_id,
            request_id=get_request_id(),
            investigation_id=result.investigation_id,
            tool_name="create_work_order",
        )
    return result


@router.get("/investigations", response_model=list[InvestigationResult])
async def list_investigations(
    request: Request,
    _principal: NeedInvestigationRead,
) -> list[InvestigationResult]:
    return await _store(request).list_results()


@router.get("/investigations/{investigation_id}", response_model=InvestigationResult)
async def get_investigation(
    investigation_id: str,
    request: Request,
    _principal: NeedInvestigationRead,
) -> InvestigationResult:
    stored = await _store(request).get(investigation_id)
    if stored is None:
        raise NotFoundError(f"Investigation {investigation_id} was not found")
    return stored


@router.get("/approvals", response_model=list[PendingApproval])
async def list_approvals(
    request: Request,
    _principal: NeedApprovalRead,
) -> list[PendingApproval]:
    return await _store(request).pending_approvals()


@router.post("/approvals/{investigation_id}/approve", response_model=InvestigationResult)
async def approve_investigation(
    investigation_id: str,
    request: Request,
    service: IndustrialServiceDep,
    llm: LLMProviderDep,
    audit: AuditLogDep,
    principal: NeedApprovalDecide,
    body: ApprovalDecision | None = None,
) -> InvestigationResult:
    decision = body or ApprovalDecision(decision="approve")
    decision = decision.model_copy(update={"decision": "approve"})
    return await _resume(investigation_id, request, service, llm, principal, audit, decision)


@router.post("/approvals/{investigation_id}/reject", response_model=InvestigationResult)
async def reject_investigation(
    investigation_id: str,
    request: Request,
    service: IndustrialServiceDep,
    llm: LLMProviderDep,
    audit: AuditLogDep,
    principal: NeedApprovalDecide,
    body: ApprovalDecision | None = None,
) -> InvestigationResult:
    decision = body or ApprovalDecision(decision="reject")
    decision = decision.model_copy(update={"decision": "reject"})
    return await _resume(investigation_id, request, service, llm, principal, audit, decision)


async def _resume(
    investigation_id: str,
    request: Request,
    service: Any,
    llm: LLMProvider,
    principal: Principal,
    audit: AuditLog | PostgresAuditLog,
    body: ApprovalDecision,
) -> InvestigationResult:
    store = _store(request)
    permit = _admit_postgres_approval(request, store)
    try:
        return await _decide(investigation_id, request, service, llm, principal, audit, body, store)
    finally:
        if permit is not None:
            permit.release()


def _admit_postgres_approval(request: Request, store: InvestigationStore) -> ApprovalPermit | None:
    """Take a pool permit before the lease checks out a connection.

    In-memory approvals do not hold that lease connection. Authentication has
    already run. A full or unsupported pool fails here and does not resume.
    """
    if not isinstance(store, PostgresInvestigationStore):
        return None
    database = cast(Database, request.app.state.database)
    return database.approval_admission.acquire()


async def _decide(
    investigation_id: str,
    request: Request,
    service: Any,
    llm: LLMProvider,
    principal: Principal,
    audit: AuditLog | PostgresAuditLog,
    body: ApprovalDecision,
    store: InvestigationStore,
) -> InvestigationResult:
    lease = await store.acquire_pending(investigation_id)
    resumed = False
    try:
        if body.decision == "approve" and lease.current.approval is None:
            raise ToolAuthorizationError("Protected write requires human approval")
        runner = _runner(request, service, llm, principal)
        view = await runner.checkpoint_view(investigation_id)
        if view.kind == "terminal" and view.result is not None:
            await _store_outcome(
                lease,
                audit,
                view.result,
                _recovery_events(principal, investigation_id, view.result),
            )
            return view.result
        if body.decision == "reject" and await _durable_work_order(
            service, investigation_id, lease.current
        ):
            raise ConflictError(
                "A work order for this investigation is already committed; reject was not applied"
            )
        if view.kind != "resumable":
            raise ConflictError("The investigation checkpoint is not ready for a new decision")
        resumed = True
        result = await runner.resume(
            investigation_id,
            {
                "decision": body.decision,
                "reason": body.reason,
                "title": body.title,
                "description": body.description,
                "priority": body.priority,
            },
        )
        await _store_outcome(
            lease,
            audit,
            result,
            _decision_events(
                principal,
                investigation_id,
                result,
                body.decision,
            ),
        )
        return result
    except BaseException as exc:
        await _adopt_after_failure(
            lease,
            audit,
            principal,
            investigation_id,
            request,
            service,
            llm,
            resumed,
        )
        raise exc
    finally:
        try:
            await lease.abort()
        except BaseException:
            pass


async def _adopt_after_failure(
    lease: ApprovalLease,
    audit: AuditLog | PostgresAuditLog,
    principal: Principal,
    investigation_id: str,
    request: Request,
    service: Any,
    llm: LLMProvider,
    resumed: bool,
) -> None:
    """Store a decision this request already finished. Do not invent one."""
    try:
        runner = _runner(request, service, llm, principal)
        view = await runner.checkpoint_view(investigation_id)
    except BaseException:
        return
    if view.kind != "terminal" or view.result is None:
        return
    try:
        events = (
            _decision_events(
                principal,
                investigation_id,
                view.result,
                _recorded_decision(view.result, "unknown"),
            )
            if resumed
            else _recovery_events(principal, investigation_id, view.result)
        )
        await _store_outcome(lease, audit, view.result, events)
    except BaseException:
        return


async def _store_outcome(
    lease: ApprovalLease,
    audit: AuditLog | PostgresAuditLog,
    result: InvestigationResult,
    events: list[AuditEvent],
) -> None:
    await lease.complete(result, events)
    if not lease.stores_audit:
        await audit.record_all(events)


async def _durable_work_order(
    service: Any, investigation_id: str, current: InvestigationResult
) -> bool:
    code = current.equipment_code
    if not code:
        return False
    key = f"investigation:{investigation_id}:create_work_order"
    if current.approval is not None:
        proposed = current.approval.proposal.get("idempotency_key")
        if isinstance(proposed, str) and proposed.strip():
            key = proposed
    orders = await service.work_orders(code)
    for order in orders:
        if order.idempotency_key == key:
            return True
        source = getattr(order, "source_investigation_id", None)
        if source is not None and str(source) == investigation_id:
            return True
    return False


def _recorded_decision(result: InvestigationResult, attempted: str) -> str:
    if result.work_order is not None:
        return "approve"
    if result.status == "rejected":
        return "reject"
    return attempted


def _decision_events(
    principal: Principal,
    investigation_id: str,
    result: InvestigationResult,
    decision: str,
) -> list[AuditEvent]:
    events = [
        _event(
            "approval_decided",
            principal,
            investigation_id,
            details={"decision": decision},
            request_id=get_request_id(),
        )
    ]
    if result.work_order is not None:
        events.append(
            _event(
                "work_order_created",
                principal,
                investigation_id,
                details={"decision": decision},
                request_id=get_request_id(),
                resource_type="work_order",
                resource_id=str(result.work_order.id),
            )
        )
    return events


def _recovery_events(
    principal: Principal,
    investigation_id: str,
    result: InvestigationResult,
) -> list[AuditEvent]:
    """The current caller found an earlier outcome. They are not its actor."""
    return [
        AuditEvent(
            id=uuid4(),
            occurred_at=datetime.now(UTC),
            event_type="approval_recovered",
            status="ok",
            username=None,
            role=None,
            actor_id=None,
            tool_name="create_work_order",
            resource_type="work_order" if result.work_order is not None else None,
            resource_id=str(result.work_order.id) if result.work_order is not None else None,
            request_id=None,
            investigation_id=investigation_id,
            details={
                "decision": _recorded_decision(result, "unknown"),
                "original_actor": "unknown",
                "recovery_actor": principal.username,
                "recovery_role": principal.role,
                "recovery_actor_id": str(principal.user_id),
            },
        )
    ]


def _event(
    event_type: str,
    principal: Principal,
    investigation_id: str,
    *,
    details: dict[str, Any],
    request_id: str | None,
    resource_type: str | None = None,
    resource_id: str | None = None,
) -> AuditEvent:
    return AuditEvent(
        id=uuid4(),
        occurred_at=datetime.now(UTC),
        event_type=event_type,
        status="ok",
        username=principal.username,
        role=principal.role,
        actor_id=principal.user_id,
        tool_name="create_work_order",
        resource_type=resource_type,
        resource_id=resource_id,
        request_id=request_id,
        investigation_id=investigation_id,
        details=details,
    )


def _runner(
    request: Request, service: Any, llm: LLMProvider, principal: Principal
) -> InvestigationRunner:
    settings = get_settings()
    gate = cast(ApprovalGate, request.app.state.approval_gate)
    searcher = cast(DocumentSearcher, request.app.state.document_searcher)
    catalog = cast(DataProductCatalog | None, getattr(request.app.state, "data_products", None))
    gateway = build_tool_gateway(
        service,
        documents=searcher,
        timeout_seconds=settings.mcp_tool_timeout_seconds,
        authorizer=CompositeAuthorizer(RoleToolAuthorizer(principal), gate),
        catalog=catalog,
    )
    as_of = settings.investigation_as_of or datetime.now(UTC)
    return InvestigationRunner(
        tools=gateway,
        llm=llm,
        as_of=as_of,
        checkpointer=request.app.state.checkpointer,
        approval_gate=gate,
    )


def _store(request: Request) -> InvestigationStore:
    store = getattr(request.app.state, "investigation_store", None)
    if store is None:
        store = MemoryInvestigationStore()
        request.app.state.investigation_store = store
    return cast(InvestigationStore, store)
