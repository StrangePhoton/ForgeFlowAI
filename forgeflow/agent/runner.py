"""Run a single investigation through the compiled LangGraph workflow."""

from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Literal
from uuid import uuid4

from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.types import Command
from opentelemetry import trace

from forgeflow.agent.graph.investigation import build_investigation_graph
from forgeflow.agent.models import (
    EvidenceBundle,
    InvestigationPlan,
    InvestigationReport,
    InvestigationResult,
    PendingApproval,
)
from forgeflow.agent.policies import ApprovalGate
from forgeflow.agent.providers.base import LLMProvider
from forgeflow.agent.state import InvestigationState
from forgeflow.domain.schemas import WorkOrderOut
from forgeflow.errors import NotFoundError
from forgeflow.mcp.runtime import McpToolGateway
from forgeflow.observability.metrics import record_agent_run, record_approval_request

_tracer = trace.get_tracer("forgeflow")

CheckpointKind = Literal["resumable", "terminal", "incomplete"]


@dataclass(frozen=True)
class CheckpointView:
    """What an approval handler may safely do with one graph checkpoint.

    ``resumable`` is an open interrupt and no work order. ``terminal`` is a
    finished run whose ``run_status`` is already ``completed`` or ``rejected``.
    ``incomplete`` is everything else, including a non-empty ``next`` with no
    interrupt. Presentation-layer status normalization is not used here.
    """

    kind: CheckpointKind
    result: InvestigationResult | None = None
    has_work_order: bool = False


class InvestigationRunner:
    def __init__(
        self,
        *,
        tools: McpToolGateway,
        llm: LLMProvider,
        as_of: datetime,
        checkpointer: Any | None = None,
        approval_gate: ApprovalGate | None = None,
    ) -> None:
        self._checkpointer = checkpointer or MemorySaver()
        self._gate = approval_gate or ApprovalGate()
        self._graph = build_investigation_graph(
            tools=tools,
            llm=llm,
            approval_gate=self._gate,
            checkpointer=self._checkpointer,
        )
        self._as_of = as_of.astimezone(UTC) if as_of.tzinfo else as_of.replace(tzinfo=UTC)

    async def run(
        self, request: str, *, investigation_id: str | None = None
    ) -> InvestigationResult:
        thread_id = investigation_id or str(uuid4())
        initial: InvestigationState = {
            "request": request,
            "as_of": self._as_of.isoformat(),
            "investigation_id": thread_id,
            "equipment_code": None,
            "analysis": None,
            "plan": None,
            "equipment": None,
            "telemetry": [],
            "alarms": [],
            "maintenance": [],
            "documents": [],
            "evidence": None,
            "report": None,
            "proposed_action": None,
            "approval": None,
            "work_order": None,
            "run_status": "running",
            "errors": [],
        }
        config = {"configurable": {"thread_id": thread_id}}
        return await self._observe("investigation.run", thread_id, initial, config, request)

    async def resume(self, investigation_id: str, decision: dict[str, Any]) -> InvestigationResult:
        config = {"configurable": {"thread_id": investigation_id}}
        snapshot = await self._graph.aget_state(config)
        if snapshot.values is None or snapshot.values == {}:
            raise NotFoundError(f"Investigation {investigation_id} was not found")
        values = dict(snapshot.values)
        request = str(values.get("request") or "")
        return await self._observe(
            "investigation.resume",
            investigation_id,
            Command(resume=decision),
            config,
            request,
        )

    async def checkpoint_view(self, investigation_id: str) -> CheckpointView:
        """Classify the checkpoint without treating unknown statuses as success."""
        config = {"configurable": {"thread_id": investigation_id}}
        snapshot = await self._graph.aget_state(config)
        values = dict(snapshot.values or {})
        if not values:
            return CheckpointView("incomplete")
        has_work_order = bool(values.get("work_order"))
        if _interrupt_payload(snapshot) is not None and not has_work_order:
            return CheckpointView("resumable")
        pending = tuple(getattr(snapshot, "next", ()) or ())
        raw_status = values.get("run_status")
        status = raw_status if isinstance(raw_status, str) else ""
        finished = (
            _interrupt_payload(snapshot) is None
            and not pending
            and status in {"completed", "rejected"}
            and not (status == "rejected" and has_work_order)
        )
        if not finished:
            return CheckpointView("incomplete", has_work_order=has_work_order)
        request = str(values.get("request") or "")
        result = _result_from_terminal_values(values, investigation_id, request, status)
        return CheckpointView("terminal", result=result, has_work_order=has_work_order)

    async def committed_outcome(self, investigation_id: str) -> InvestigationResult | None:
        """Return a finished checkpoint, or None when the run is not terminal.

        None means either the interrupt is still open or the checkpoint is
        incomplete. It is not permission to apply a conflicting decision when a
        work order already exists.
        """
        view = await self.checkpoint_view(investigation_id)
        if view.kind != "terminal":
            return None
        return view.result

    async def _observe(
        self,
        span_name: str,
        investigation_id: str,
        payload: Any,
        config: dict[str, Any],
        request: str,
    ) -> InvestigationResult:
        started = perf_counter()
        outcome = "error"
        try:
            with _tracer.start_as_current_span(span_name) as span:
                span.set_attribute("forgeflow.investigation_id", investigation_id)
                raw = await self._invoke(payload, config)
                if span_name == "investigation.resume" and not request:
                    request = str(raw.get("request") or "")
                result = await self._to_result(raw, investigation_id, request)
                outcome = result.status
                if outcome == "awaiting_approval":
                    record_approval_request()
                return result
        finally:
            record_agent_run(outcome, perf_counter() - started, workflow="investigation")

    async def _invoke(self, payload: Any, config: dict[str, Any]) -> dict[str, Any]:
        try:
            raw = await self._graph.ainvoke(payload, config)
        except GraphInterrupt:
            snapshot = await self._graph.aget_state(config)
            return dict(snapshot.values or {})
        return dict(raw or {})

    async def _to_result(
        self,
        raw: dict[str, Any],
        thread_id: str,
        request: str,
    ) -> InvestigationResult:
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = await self._graph.aget_state(config)
        values = dict(snapshot.values or raw)
        pending = _interrupt_payload(snapshot) or _interrupt_from_values(raw)
        status = str(values.get("run_status") or "completed")
        approval_view: PendingApproval | None = None
        if pending is not None:
            status = "awaiting_approval"
            raw_proposal = pending.get("proposal")
            proposal = raw_proposal if isinstance(raw_proposal, dict) else {}
            approval_view = PendingApproval(
                investigation_id=thread_id,
                tool_name=str(proposal.get("tool") or "create_work_order"),
                risk=str(pending.get("risk") or "high"),
                proposal=proposal,
            )
        if status not in {"completed", "awaiting_approval", "rejected"}:
            status = "awaiting_approval" if pending is not None else "completed"
        work_order = None
        if values.get("work_order"):
            work_order = WorkOrderOut.model_validate(values["work_order"])
        plan = InvestigationPlan.model_validate(values.get("plan") or {})
        evidence = EvidenceBundle.model_validate(values.get("evidence") or {})
        report = InvestigationReport.model_validate(
            values.get("report") or {"title": "Investigation", "summary": ""}
        )
        return InvestigationResult(
            request=request,
            equipment_code=values.get("equipment_code"),
            plan=plan,
            evidence=evidence,
            report=report,
            status=status,  # type: ignore[arg-type]
            investigation_id=thread_id,
            approval=approval_view,
            work_order=work_order,
        )


def _interrupt_from_values(raw: dict[str, Any]) -> dict[str, Any] | None:
    interrupts = raw.get("__interrupt__")
    if isinstance(interrupts, (list, tuple)):
        for item in interrupts:
            value = getattr(item, "value", item)
            if isinstance(value, dict):
                return value
    return None


def _result_from_terminal_values(
    values: dict[str, Any],
    thread_id: str,
    request: str,
    status: str,
) -> InvestigationResult:
    """Build a result from a checkpoint that is already terminal.

    ``status`` is stored as given. Unknown values are not rewritten to completed.
    """
    work_order = None
    if values.get("work_order"):
        work_order = WorkOrderOut.model_validate(values["work_order"])
    return InvestigationResult(
        request=request,
        equipment_code=values.get("equipment_code"),
        plan=InvestigationPlan.model_validate(values.get("plan") or {}),
        evidence=EvidenceBundle.model_validate(values.get("evidence") or {}),
        report=InvestigationReport.model_validate(
            values.get("report") or {"title": "Investigation", "summary": ""}
        ),
        status=status,  # type: ignore[arg-type]
        investigation_id=thread_id,
        approval=None,
        work_order=work_order,
    )


def _interrupt_payload(snapshot: Any) -> dict[str, Any] | None:
    tasks = getattr(snapshot, "tasks", ()) or ()
    for task in tasks:
        interrupts = getattr(task, "interrupts", ()) or ()
        for item in interrupts:
            value = getattr(item, "value", item)
            if isinstance(value, dict):
                return value
    return None
