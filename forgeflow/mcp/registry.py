"""Validated, timed, authorized MCP tool execution over an IndustrialReader."""

import asyncio
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Any

from pydantic import BaseModel, ValidationError

from forgeflow.errors import (
    ForgeFlowError,
    SnapshotInvalidError,
    ToolTimeoutError,
    ToolValidationError,
)
from forgeflow.lakehouse.catalog import DataProductCatalog
from forgeflow.mcp.authz import AllowAllAuthorizer, ToolAuthorizer
from forgeflow.mcp.schemas import (
    CREATE_WORK_ORDER,
    DESCRIBE_DATA_PRODUCT,
    GET_ALARM_HISTORY,
    GET_EQUIPMENT,
    GET_MAINTENANCE_HISTORY,
    GET_SENSOR_HISTORY,
    LIST_DATA_PRODUCTS,
    QUERY_DATA_PRODUCT,
    SEARCH_DOCUMENTATION,
    AlarmHistoryResult,
    CreateWorkOrderInput,
    DataProductNameInput,
    DocumentationHit,
    DocumentationSearchResult,
    EmptyInput,
    EquipmentIdInput,
    HistoryWindowInput,
    MaintenanceHistoryResult,
    SearchDocumentationInput,
    SensorHistoryResult,
)
from forgeflow.observability.logging import get_logger
from forgeflow.observability.metrics import record_retrieval, record_tool_call
from forgeflow.retrieval.search.hits import DocumentSearcher
from forgeflow.services.protocols import IndustrialReader

logger = get_logger(__name__)

Handler = Callable[[BaseModel], Awaitable[dict[str, Any]]]


class ToolRegistry:
    """Deterministic execution layer wrapped by MCP servers."""

    def __init__(
        self,
        reader: IndustrialReader,
        *,
        documents: DocumentSearcher | None = None,
        timeout_seconds: float = 15.0,
        authorizer: ToolAuthorizer | None = None,
        catalog: DataProductCatalog | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._authorizer = authorizer or AllowAllAuthorizer()
        self._inputs: dict[str, type[BaseModel]] = {
            GET_EQUIPMENT: EquipmentIdInput,
            GET_SENSOR_HISTORY: HistoryWindowInput,
            GET_ALARM_HISTORY: HistoryWindowInput,
            GET_MAINTENANCE_HISTORY: EquipmentIdInput,
            SEARCH_DOCUMENTATION: SearchDocumentationInput,
            CREATE_WORK_ORDER: CreateWorkOrderInput,
            LIST_DATA_PRODUCTS: EmptyInput,
            DESCRIBE_DATA_PRODUCT: DataProductNameInput,
            QUERY_DATA_PRODUCT: DataProductNameInput,
        }
        self._handlers: dict[str, Handler] = {
            GET_EQUIPMENT: self._get_equipment,
            GET_SENSOR_HISTORY: self._get_sensor_history,
            GET_ALARM_HISTORY: self._get_alarm_history,
            GET_MAINTENANCE_HISTORY: self._get_maintenance_history,
            SEARCH_DOCUMENTATION: self._search_documentation,
            CREATE_WORK_ORDER: self._create_work_order,
            LIST_DATA_PRODUCTS: self._list_data_products,
            DESCRIBE_DATA_PRODUCT: self._describe_data_product,
            QUERY_DATA_PRODUCT: self._query_data_product,
        }
        self._reader = reader
        self._documents = documents
        self._catalog = catalog

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    async def invoke(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        started = perf_counter()
        ok = False
        try:
            result = await self._invoke(name, arguments)
            ok = True
            return result
        finally:
            elapsed = perf_counter() - started
            record_tool_call(name, ok, elapsed)
            if name == SEARCH_DOCUMENTATION:
                record_retrieval(ok, elapsed)

    async def _invoke(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        payload = arguments or {}
        self._authorizer.authorize(name, payload)
        input_model = self._inputs.get(name)
        handler = self._handlers.get(name)
        if input_model is None or handler is None:
            raise ForgeFlowError(f"Unknown tool {name}", code="unknown_tool", status_code=404)
        try:
            parsed = input_model.model_validate(payload)
        except ValidationError as exc:
            raise ToolValidationError(
                f"Invalid arguments for {name}",
                details={"errors": exc.errors()},
            ) from exc
        try:
            result = await asyncio.wait_for(handler(parsed), timeout=self._timeout_seconds)
        except TimeoutError as exc:
            logger.warning("mcp_tool_timeout", extra={"forgeflow": {"tool": name}})
            raise ToolTimeoutError(f"Tool {name} timed out") from exc
        logger.info("mcp_tool_call", extra={"forgeflow": {"tool": name, "ok": True}})
        return result

    async def _get_equipment(self, payload: BaseModel) -> dict[str, Any]:
        args = EquipmentIdInput.model_validate(payload.model_dump())
        item = await self._reader.get_equipment(args.equipment_id)
        return item.model_dump(mode="json")

    async def _get_sensor_history(self, payload: BaseModel) -> dict[str, Any]:
        args = HistoryWindowInput.model_validate(payload.model_dump())
        items = await self._reader.sensor_history(
            args.equipment_id, start=args.start, end=args.end, limit=args.limit
        )
        return SensorHistoryResult(count=len(items), items=items).model_dump(mode="json")

    async def _get_alarm_history(self, payload: BaseModel) -> dict[str, Any]:
        args = HistoryWindowInput.model_validate(payload.model_dump())
        items = await self._reader.alarm_history(
            args.equipment_id, start=args.start, end=args.end, limit=args.limit
        )
        return AlarmHistoryResult(count=len(items), items=items).model_dump(mode="json")

    async def _get_maintenance_history(self, payload: BaseModel) -> dict[str, Any]:
        args = EquipmentIdInput.model_validate(payload.model_dump())
        items = await self._reader.maintenance_history(args.equipment_id)
        return MaintenanceHistoryResult(count=len(items), items=items).model_dump(mode="json")

    async def _search_documentation(self, payload: BaseModel) -> dict[str, Any]:
        args = SearchDocumentationInput.model_validate(payload.model_dump())
        if self._documents is None:
            return DocumentationSearchResult(count=0, items=[]).model_dump(mode="json")
        hits = await self._documents.search(
            args.query, equipment_id=args.equipment_id, limit=args.limit
        )
        items = [
            DocumentationHit(
                title=hit.title,
                source_path=hit.source_path,
                content=hit.content,
                score=hit.score,
                equipment_codes=hit.equipment_codes,
            )
            for hit in hits
        ]
        return DocumentationSearchResult(count=len(items), items=items).model_dump(mode="json")

    async def _create_work_order(self, payload: BaseModel) -> dict[str, Any]:
        args = CreateWorkOrderInput.model_validate(payload.model_dump())
        created = await self._reader.create_work_order(
            equipment_id=args.equipment_id,
            title=args.title,
            description=args.description,
            priority=args.priority,
            idempotency_key=args.idempotency_key,
            source_investigation_id=args.source_investigation_id,
        )
        return created.model_dump(mode="json")

    async def _list_data_products(self, payload: BaseModel) -> dict[str, Any]:
        del payload
        return self._require_catalog().list_products().model_dump(mode="json")

    async def _describe_data_product(self, payload: BaseModel) -> dict[str, Any]:
        args = DataProductNameInput.model_validate(payload.model_dump())
        return self._require_catalog().describe_product(args.product).model_dump(mode="json")

    async def _query_data_product(self, payload: BaseModel) -> dict[str, Any]:
        args = DataProductNameInput.model_validate(payload.model_dump())
        return self._require_catalog().query_product(args.product).model_dump(mode="json")

    def _require_catalog(self) -> DataProductCatalog:
        if self._catalog is None:
            raise SnapshotInvalidError("LakeForge snapshot catalog is not configured")
        return self._catalog
