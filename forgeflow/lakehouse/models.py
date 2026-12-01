"""Typed LakeForge contract and snapshot documents."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

AnalyticsIntent = Literal["fleet_activity", "site_activity", "maintenance_alarms"]
PublicationStatus = Literal["succeeded", "unverified"]

PRODUCT_FLEET = "fleet.vehicle_activity"
PRODUCT_SITE = "operations.site_activity"
PRODUCT_ALARMS = "maintenance.alarm_events"

INTENT_PRODUCTS: dict[AnalyticsIntent, str] = {
    "fleet_activity": PRODUCT_FLEET,
    "site_activity": PRODUCT_SITE,
    "maintenance_alarms": PRODUCT_ALARMS,
}

COUNT_FIELDS: dict[str, tuple[str, ...]] = {
    PRODUCT_FLEET: ("event_count", "timed_event_count", "alarm_count", "work_order_count"),
    PRODUCT_SITE: ("vehicle_count", "event_count", "alarm_count", "work_order_count"),
    PRODUCT_ALARMS: (),
}

REQUIRED_STRINGS: dict[str, tuple[str, ...]] = {
    PRODUCT_FLEET: ("vehicle_id", "site_id", "asset_type", "model_code", "status"),
    PRODUCT_SITE: ("site_id", "site_name"),
    PRODUCT_ALARMS: ("alarm_id", "vehicle_id", "alarm_code", "severity", "raised_at"),
}

NULLABLE_STRINGS: dict[str, tuple[str, ...]] = {
    PRODUCT_FLEET: ("first_event_time", "last_event_time"),
    PRODUCT_SITE: (),
    PRODUCT_ALARMS: ("event_id",),
}

GRAIN_KEYS: dict[str, str] = {
    PRODUCT_FLEET: "vehicle_id",
    PRODUCT_SITE: "site_id",
    PRODUCT_ALARMS: "alarm_id",
}

SNAPSHOT_LIMITATIONS = (
    "This is a governed snapshot, not a live or streaming query.",
    "Rows are synthetic reference-platform data.",
    "Quality requirements are publication gates, not proof every source row passed every check.",
    "LakeForge vehicle and site identifiers are not ForgeFlow equipment codes.",
    "Recorded alarm counts are not evidence of equipment failure, probability, or root cause.",
)


class RefusedProduct(BaseModel):
    name: str
    reason: str


class ContractProvenance(BaseModel):
    source_repository: str
    source_commit: str
    expected_descriptor_version: int
    copied_at: str | None = None


class DataProductDescriptor(BaseModel):
    name: str
    domain: str
    version: int
    description: str
    owner: str
    freshness: str
    classification: str
    compatibility: str
    quality_requirements: list[str]
    columns: list[str]


class DataProductSummary(BaseModel):
    name: str
    domain: str
    version: int
    description: str
    freshness: str
    classification: str
    snapshot_available: bool
    snapshot_run_id: str | None = None


class DataProductListResult(BaseModel):
    count: int
    items: list[DataProductSummary]
    refused: list[RefusedProduct]
    contract_commit: str
    expected_descriptor_version: int
    snapshot_run_id: str | None = None


class DataProductDescribeResult(BaseModel):
    name: str
    domain: str
    version: int
    description: str
    owner: str
    freshness: str
    classification: str
    compatibility: str
    quality_requirements: list[str]
    columns: list[str]
    expected_descriptor_version: int
    snapshot_available: bool
    snapshot_run_id: str | None = None
    limitations: list[str]


class DataProductQueryResult(BaseModel):
    product: str
    run_id: str
    columns: list[str]
    row_count: int
    rows: list[dict[str, Any]]
    descriptor_version: int
    published_version: int | None
    publication_status: PublicationStatus
    freshness: str
    classification: str
    quality_requirements: list[str]
    snapshot_sha256: str
    manifest_consistent: bool | None
    contract_commit: str
    limitations: list[str]


class AnalyticsFinding(BaseModel):
    kind: Literal["FACT"] = "FACT"
    statement: str
    source: str = "query_data_product"
    product: str
    run_id: str
    snapshot_sha256: str
    source_fields: list[str]
    entity_id: str | None = None


class AnalyticsProvenance(BaseModel):
    product: str | None = None
    run_id: str | None = None
    snapshot_sha256: str | None = None
    descriptor_version: int | None = None
    published_version: int | None = None
    publication_status: str | None = None
    classification: str | None = None
    freshness: str | None = None
    contract_commit: str | None = None
    source_fields: list[str] = Field(default_factory=list)


class AnalyticsRequest(BaseModel):
    intent: AnalyticsIntent
    request: str = Field(default="", max_length=4000)


class RankedRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_id: str
    label: str
    alarm_count: int | None = None
    event_count: int | None = None
    work_order_count: int | None = None
    vehicle_count: int | None = None
    timed_event_count: int | None = None


class NamedCount(BaseModel):
    name: str
    count: int


class AnalyticsResult(BaseModel):
    request: str
    intent: AnalyticsIntent
    product: str | None
    status: Literal["completed", "unsupported", "unavailable", "invalid"]
    summary: str
    findings: list[AnalyticsFinding]
    rankings: list[RankedRow] = Field(default_factory=list)
    distributions: list[NamedCount] = Field(default_factory=list)
    provenance: AnalyticsProvenance
    limitations: list[str]
    tools_invoked: list[str] = Field(default_factory=list)
