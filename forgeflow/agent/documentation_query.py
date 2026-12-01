"""Deterministic documentation search query built from structured investigation data."""

from collections.abc import Iterable, Mapping
from typing import Any

MAX_QUERY_CHARS = 2000
MAX_REQUEST_CHARS = 500
_EQUIPMENT_FIELDS = ("name", "equipment_type", "model", "manufacturer")


def build_documentation_query(
    *,
    equipment_code: str,
    equipment: Mapping[str, Any] | None,
    alarms: Iterable[Mapping[str, Any]],
    maintenance: Iterable[Mapping[str, Any]],
    request: str,
) -> str:
    """Describe the resolved asset and what was actually observed on it.

    The query only uses data already retrieved for this investigation: the equipment
    record, distinct alarm codes, maintenance titles, and the operator request. It adds no
    fixed vocabulary, so a pump investigation is never searched with CNC cooling terms.
    The request text is untrusted, but it only ranks chunks inside the equipment scope
    enforced by the searcher and never reaches authorization or approval logic.
    """
    parts: list[str] = [equipment_code]
    if equipment:
        for field in _EQUIPMENT_FIELDS:
            value = equipment.get(field)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
    parts.extend(_distinct_strings(alarm.get("code") for alarm in alarms))
    parts.extend(_distinct_strings(record.get("title") for record in maintenance))
    cleaned_request = " ".join(request.split())[:MAX_REQUEST_CHARS]
    if cleaned_request:
        parts.append(cleaned_request)
    return " ".join(parts)[:MAX_QUERY_CHARS]


def _distinct_strings(values: Iterable[object]) -> list[str]:
    return sorted({value.strip() for value in values if isinstance(value, str) and value.strip()})
