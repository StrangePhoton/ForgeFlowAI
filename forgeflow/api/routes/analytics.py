"""Request-scoped operational analytics over pinned LakeForge snapshots."""

from typing import Any, cast

from fastapi import APIRouter, Request

from forgeflow.agent.analytics_runner import AnalyticsRunner
from forgeflow.api.deps import AuditLogDep, IndustrialServiceDep, NeedInvestigationCreate
from forgeflow.config import get_settings
from forgeflow.lakehouse.catalog import DataProductCatalog
from forgeflow.lakehouse.models import AnalyticsRequest, AnalyticsResult
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.observability.logging import get_request_id
from forgeflow.retrieval.search.hits import DocumentSearcher
from forgeflow.security.tool_authz import (
    CompositeAuthorizer,
    ReadOnlyToolAuthorizer,
    RoleToolAuthorizer,
)

router = APIRouter(tags=["analytics"])


@router.post("/analytics", response_model=AnalyticsResult)
async def create_analytics(
    body: AnalyticsRequest,
    request: Request,
    service: IndustrialServiceDep,
    audit: AuditLogDep,
    principal: NeedInvestigationCreate,
) -> AnalyticsResult:
    runner = _runner(request, service, principal)
    result = await runner.run(body)
    await audit.record(
        "analytics_completed",
        status="ok" if result.status == "completed" else result.status,
        username=principal.username,
        role=principal.role,
        actor_id=principal.user_id,
        request_id=get_request_id(),
        tool_name="query_data_product",
        resource_type="data_product",
        resource_id=result.product,
        details={
            "intent": result.intent,
            "status": result.status,
            "run_id": result.provenance.run_id,
        },
    )
    return result


def _runner(request: Request, service: Any, principal: Any) -> AnalyticsRunner:
    settings = get_settings()
    searcher = cast(DocumentSearcher, request.app.state.document_searcher)
    catalog = cast(DataProductCatalog | None, getattr(request.app.state, "data_products", None))
    gateway = build_tool_gateway(
        service,
        documents=searcher,
        timeout_seconds=settings.mcp_tool_timeout_seconds,
        authorizer=CompositeAuthorizer(
            ReadOnlyToolAuthorizer(),
            RoleToolAuthorizer(principal),
        ),
        catalog=catalog,
    )
    return AnalyticsRunner(tools=gateway)
