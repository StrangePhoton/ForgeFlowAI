"""Read-only analytics nodes. Facts come from MCP query results, not the LLM."""

from __future__ import annotations

import json
from typing import Any

from forgeflow.agent.state.analytics import AnalyticsState
from forgeflow.errors import ForgeFlowError, ProductRefusedError, SnapshotInvalidError
from forgeflow.lakehouse.analytics import compute_analytics, product_for_intent
from forgeflow.lakehouse.models import (
    INTENT_PRODUCTS,
    SNAPSHOT_LIMITATIONS,
    AnalyticsProvenance,
    DataProductQueryResult,
)
from forgeflow.mcp.runtime import McpToolGateway
from forgeflow.mcp.schemas import DESCRIBE_DATA_PRODUCT, LIST_DATA_PRODUCTS, QUERY_DATA_PRODUCT
from forgeflow.security.untrusted import wrap_untrusted


class AnalyticsNodes:
    def __init__(self, tools: McpToolGateway) -> None:
        self._tools = tools

    async def resolve_intent(self, state: AnalyticsState) -> dict[str, Any]:
        intent = str(state["intent"])
        if intent not in INTENT_PRODUCTS:
            return {"status": "unsupported", "errors": [f"Unsupported analytics intent {intent}"]}
        product = product_for_intent(intent)
        wrap_untrusted("analytics_request", str(state.get("request") or ""))
        return {
            "product": product,
            "status": "running",
            "errors": [],
            "limitations": list(SNAPSHOT_LIMITATIONS),
        }

    async def list_products(self, state: AnalyticsState) -> dict[str, Any]:
        del state
        catalog = await self._tools.call(LIST_DATA_PRODUCTS, {})
        return {"catalog": catalog}

    async def describe_product(self, state: AnalyticsState) -> dict[str, Any]:
        description = await self._tools.call(DESCRIBE_DATA_PRODUCT, {"product": state["product"]})
        return {"description": description}

    async def query_product(self, state: AnalyticsState) -> dict[str, Any]:
        try:
            snapshot = await self._tools.call(QUERY_DATA_PRODUCT, {"product": state["product"]})
        except ProductRefusedError as exc:
            return {"status": "unsupported", "errors": [exc.message], "snapshot": None}
        except SnapshotInvalidError as exc:
            status = (
                "unavailable"
                if "not available" in exc.message or "not configured" in exc.message
                else "invalid"
            )
            return {"status": status, "errors": [exc.message], "snapshot": None}
        except ForgeFlowError as exc:
            if exc.code == "not_found":
                return {"status": "unsupported", "errors": [exc.message], "snapshot": None}
            return {"status": "invalid", "errors": [exc.message], "snapshot": None}
        wrap_untrusted(
            "lakeforge_snapshot", json.dumps(snapshot.get("rows", []), default=str)[:8000]
        )
        return {"snapshot": snapshot, "status": "running"}

    async def compute_facts(self, state: AnalyticsState) -> dict[str, Any]:
        if state.get("status") in {"unsupported", "unavailable", "invalid"}:
            return {
                "summary": state["errors"][0]
                if state.get("errors")
                else "Analytics could not run.",
                "findings": [],
                "rankings": [],
                "distributions": [],
                "provenance": AnalyticsProvenance().model_dump(mode="json"),
            }
        snapshot = DataProductQueryResult.model_validate(state["snapshot"])
        intent = str(state["intent"])
        if intent not in INTENT_PRODUCTS:
            return {
                "status": "unsupported",
                "summary": f"Unsupported analytics intent {intent}",
                "findings": [],
                "rankings": [],
                "distributions": [],
                "provenance": AnalyticsProvenance().model_dump(mode="json"),
            }
        summary, findings, rankings, distributions = compute_analytics(intent, snapshot)
        provenance = AnalyticsProvenance(
            product=snapshot.product,
            run_id=snapshot.run_id,
            snapshot_sha256=snapshot.snapshot_sha256,
            descriptor_version=snapshot.descriptor_version,
            published_version=snapshot.published_version,
            publication_status=snapshot.publication_status,
            classification=snapshot.classification,
            freshness=snapshot.freshness,
            contract_commit=snapshot.contract_commit,
            source_fields=list(snapshot.columns),
        )
        return {
            "summary": summary,
            "findings": [item.model_dump(mode="json") for item in findings],
            "rankings": [item.model_dump(mode="json") for item in rankings],
            "distributions": [item.model_dump(mode="json") for item in distributions],
            "provenance": provenance.model_dump(mode="json"),
            "limitations": list(snapshot.limitations),
            "status": "completed",
        }

    async def write_report(self, state: AnalyticsState) -> dict[str, Any]:
        invoked = [item.name for item in self._tools.invocations]
        if "create_work_order" in invoked:
            return {
                "status": "invalid",
                "errors": ["Analytics workflow invoked a protected write"],
                "tools_invoked": invoked,
            }
        return {"tools_invoked": invoked}
