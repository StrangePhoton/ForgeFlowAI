"""Typed state for the read-only operational analytics graph."""

from typing import Any, TypedDict


class AnalyticsState(TypedDict):
    request: str
    intent: str
    product: str
    catalog: dict[str, Any] | None
    description: dict[str, Any] | None
    snapshot: dict[str, Any] | None
    summary: str
    findings: list[dict[str, Any]]
    rankings: list[dict[str, Any]]
    distributions: list[dict[str, Any]]
    provenance: dict[str, Any] | None
    limitations: list[str]
    tools_invoked: list[str]
    status: str
    errors: list[str]
