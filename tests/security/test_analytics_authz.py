"""Analytics cannot invoke protected writes even for a manager."""

import pytest
from forgeflow.domain.seed.constants import CNC_CODE, DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.errors import ToolAuthorizationError
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.mcp.schemas import CREATE_WORK_ORDER, LIST_DATA_PRODUCTS
from forgeflow.security.accounts import principal_for_role
from forgeflow.security.tool_authz import (
    CompositeAuthorizer,
    ReadOnlyToolAuthorizer,
    RoleToolAuthorizer,
)
from forgeflow.services.snapshot import InMemoryIndustrialReader
from tests.lakeforge_support import catalog_for, fleet_row, write_snapshot


@pytest.mark.asyncio
async def test_analytics_gateway_denies_work_order(tmp_path) -> None:
    write_snapshot(tmp_path, "fleet.vehicle_activity", [fleet_row("VEH-0001")])
    reader = InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))
    gateway = build_tool_gateway(
        reader,
        authorizer=CompositeAuthorizer(
            ReadOnlyToolAuthorizer(),
            RoleToolAuthorizer(principal_for_role("maintenance_manager")),
        ),
        catalog=catalog_for(tmp_path),
    )
    listed = await gateway.call(LIST_DATA_PRODUCTS, {})
    assert listed["count"] == 3
    with pytest.raises(ToolAuthorizationError, match="protected writes"):
        await gateway.call(
            CREATE_WORK_ORDER,
            {
                "equipment_id": CNC_CODE,
                "title": "nope",
                "description": "nope",
                "priority": "high",
                "idempotency_key": "analytics:forbidden",
            },
        )
    assert reader._created_work_orders == []


@pytest.mark.asyncio
async def test_engineer_can_read_data_products(tmp_path) -> None:
    write_snapshot(tmp_path, "fleet.vehicle_activity", [fleet_row("VEH-0001")])
    gateway = build_tool_gateway(
        InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK)),
        authorizer=RoleToolAuthorizer(principal_for_role("engineer")),
        catalog=catalog_for(tmp_path),
    )
    payload = await gateway.call("query_data_product", {"product": "fleet.vehicle_activity"})
    assert payload["row_count"] == 1
