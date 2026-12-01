"""Pydantic schemas for MCP tool inputs and outputs."""

from datetime import datetime

from pydantic import BaseModel, Field

from forgeflow.domain.schemas import AlarmOut, MaintenanceRecordOut, SensorReadingOut
from forgeflow.domain.seed.constants import DEFAULT_HISTORY_LIMIT, MAX_HISTORY_LIMIT

GET_EQUIPMENT = "get_equipment"
GET_SENSOR_HISTORY = "get_sensor_history"
GET_ALARM_HISTORY = "get_alarm_history"
GET_MAINTENANCE_HISTORY = "get_maintenance_history"
SEARCH_DOCUMENTATION = "search_documentation"
CREATE_WORK_ORDER = "create_work_order"
LIST_DATA_PRODUCTS = "list_data_products"
DESCRIBE_DATA_PRODUCT = "describe_data_product"
QUERY_DATA_PRODUCT = "query_data_product"

EQUIPMENT_TOOLS = (GET_EQUIPMENT, GET_SENSOR_HISTORY, GET_ALARM_HISTORY)
MAINTENANCE_TOOLS = (GET_MAINTENANCE_HISTORY, CREATE_WORK_ORDER)
DOCUMENTATION_TOOLS = (SEARCH_DOCUMENTATION,)
DATA_PRODUCT_TOOLS = (LIST_DATA_PRODUCTS, DESCRIBE_DATA_PRODUCT, QUERY_DATA_PRODUCT)
ALL_TOOLS = EQUIPMENT_TOOLS + MAINTENANCE_TOOLS + DOCUMENTATION_TOOLS + DATA_PRODUCT_TOOLS


class EquipmentIdInput(BaseModel):
    equipment_id: str = Field(min_length=1, max_length=64)


class HistoryWindowInput(BaseModel):
    equipment_id: str = Field(min_length=1, max_length=64)
    start: datetime | None = None
    end: datetime | None = None
    limit: int = Field(default=DEFAULT_HISTORY_LIMIT, ge=1, le=MAX_HISTORY_LIMIT)


class SensorHistoryResult(BaseModel):
    count: int
    items: list[SensorReadingOut]


class AlarmHistoryResult(BaseModel):
    count: int
    items: list[AlarmOut]


class MaintenanceHistoryResult(BaseModel):
    count: int
    items: list[MaintenanceRecordOut]


class SearchDocumentationInput(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    equipment_id: str | None = None
    limit: int = Field(default=5, ge=1, le=20)


class DocumentationHit(BaseModel):
    title: str
    source_path: str
    content: str
    score: float
    equipment_codes: list[str] = Field(default_factory=list)


class DocumentationSearchResult(BaseModel):
    count: int
    items: list[DocumentationHit]


class CreateWorkOrderInput(BaseModel):
    equipment_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=256)
    description: str = Field(min_length=1, max_length=4000)
    priority: str = Field(default="high", min_length=1, max_length=16)
    idempotency_key: str = Field(min_length=1, max_length=128)
    source_investigation_id: str | None = None


class EmptyInput(BaseModel):
    pass


class DataProductNameInput(BaseModel):
    product: str = Field(min_length=1, max_length=128)


class ToolInfo(BaseModel):
    name: str
    description: str
    server: str
    input_schema: dict[str, object]
