"""Run one read-only analytics request. Results are request-scoped and not persisted."""

from time import perf_counter
from typing import Any

from opentelemetry import trace

from forgeflow.agent.graph.analytics import build_analytics_graph
from forgeflow.lakehouse.analytics import product_for_intent
from forgeflow.lakehouse.models import (
    SNAPSHOT_LIMITATIONS,
    AnalyticsFinding,
    AnalyticsProvenance,
    AnalyticsRequest,
    AnalyticsResult,
    NamedCount,
    RankedRow,
)
from forgeflow.mcp.runtime import McpToolGateway
from forgeflow.observability.metrics import record_agent_run

_tracer = trace.get_tracer("forgeflow")


def _to_result(body: AnalyticsRequest, raw: dict[str, Any]) -> AnalyticsResult:
    status = str(raw.get("status") or "invalid")
    if status not in {"completed", "unsupported", "unavailable", "invalid"}:
        status = "invalid"
    findings = [AnalyticsFinding.model_validate(item) for item in raw.get("findings") or []]
    rankings = [RankedRow.model_validate(item) for item in raw.get("rankings") or []]
    distributions = [NamedCount.model_validate(item) for item in raw.get("distributions") or []]
    provenance_raw = raw.get("provenance") or {}
    provenance = AnalyticsProvenance.model_validate(provenance_raw)
    summary = str(raw.get("summary") or "")
    if not summary and raw.get("errors"):
        summary = str(raw["errors"][0])
    return AnalyticsResult(
        request=body.request or body.intent,
        intent=body.intent,
        product=str(raw.get("product") or "") or None,
        status=status,  # type: ignore[arg-type]
        summary=summary,
        findings=findings,
        rankings=rankings,
        distributions=distributions,
        provenance=provenance,
        limitations=list(raw.get("limitations") or SNAPSHOT_LIMITATIONS),
        tools_invoked=list(raw.get("tools_invoked") or []),
    )


class AnalyticsRunner:
    def __init__(self, *, tools: McpToolGateway) -> None:
        self._tools = tools
        self._graph = build_analytics_graph(tools=tools)

    async def run(self, body: AnalyticsRequest) -> AnalyticsResult:
        started = perf_counter()
        outcome = "error"
        try:
            with _tracer.start_as_current_span("analytics.run") as span:
                span.set_attribute("forgeflow.analytics_intent", body.intent)
                initial = {
                    "request": body.request,
                    "intent": body.intent,
                    "product": product_for_intent(body.intent),
                    "catalog": None,
                    "description": None,
                    "snapshot": None,
                    "summary": "",
                    "findings": [],
                    "rankings": [],
                    "distributions": [],
                    "provenance": None,
                    "limitations": list(SNAPSHOT_LIMITATIONS),
                    "tools_invoked": [],
                    "status": "running",
                    "errors": [],
                }
                raw = dict(await self._graph.ainvoke(initial) or {})
                result = _to_result(body, raw)
                outcome = result.status
                return result
        finally:
            record_agent_run(outcome, perf_counter() - started, workflow="analytics")
