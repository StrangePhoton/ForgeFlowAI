"""Helpers for LakeForge snapshot adapter tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from forgeflow.lakehouse.catalog import DataProductCatalog
from forgeflow.lakehouse.contracts import default_contract_dir

FLEET = "fleet.vehicle_activity"
SITE = "operations.site_activity"
ALARMS = "maintenance.alarm_events"
RUN_ID = "product-tiny"


def fleet_row(
    vehicle_id: str,
    *,
    site_id: str = "SITE-ALPHA",
    alarm_count: int = 0,
    event_count: int = 1,
    work_order_count: int = 0,
    timed_event_count: int = 1,
) -> dict[str, Any]:
    return {
        "vehicle_id": vehicle_id,
        "site_id": site_id,
        "asset_type": "haul_truck",
        "model_code": "HT-1",
        "status": "active",
        "event_count": event_count,
        "timed_event_count": timed_event_count,
        "first_event_time": "2026-01-12T12:00:00+00:00",
        "last_event_time": "2026-01-12T12:10:00+00:00",
        "alarm_count": alarm_count,
        "work_order_count": work_order_count,
        "_landing_run_id": RUN_ID,
    }


def site_row(site_id: str, site_name: str, **counts: int) -> dict[str, Any]:
    return {
        "site_id": site_id,
        "site_name": site_name,
        "vehicle_count": counts.get("vehicle_count", 1),
        "event_count": counts.get("event_count", 1),
        "alarm_count": counts.get("alarm_count", 0),
        "work_order_count": counts.get("work_order_count", 0),
        "_landing_run_id": RUN_ID,
    }


def alarm_row(
    alarm_id: str, vehicle_id: str, *, code: str = "OVERHEAT", severity: str = "high"
) -> dict[str, Any]:
    return {
        "alarm_id": alarm_id,
        "vehicle_id": vehicle_id,
        "event_id": None,
        "alarm_code": code,
        "severity": severity,
        "raised_at": "2026-01-12T12:00:00+00:00",
        "_landing_run_id": RUN_ID,
    }


def write_snapshot(
    root: Path,
    product: str,
    rows: list[dict[str, Any]],
    *,
    run_id: str = RUN_ID,
    columns: list[str] | None = None,
) -> Path:
    run_dir = root / f"run_id={run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    if columns is None:
        columns = list(rows[0].keys()) if rows else []
    path = run_dir / f"{product}.json"
    path.write_text(
        json.dumps(
            {"product": product, "run_id": run_id, "columns": columns, "rows": rows}, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def write_manifest(
    root: Path,
    *,
    run_id: str = RUN_ID,
    products: dict[str, dict[str, Any]] | None = None,
    status: str = "succeeded",
) -> Path:
    run_dir = root / f"run_id={run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "landing_run_id": run_id,
        "silver_path": "isolated",
        "quality_path": "isolated",
        "products": products
        or {
            FLEET: {"version": 1, "rows": 1, "table": "fleet_vehicle_activity"},
            SITE: {"version": 1, "rows": 1, "table": "operations_site_activity"},
            ALARMS: {"version": 1, "rows": 1, "table": "maintenance_alarm_events"},
        },
        "status": status,
    }
    path = run_dir / "manifest.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def catalog_for(
    root: Path, *, run_id: str | None = RUN_ID, max_rows: int = 100, max_bytes: int = 200000
) -> DataProductCatalog:
    return DataProductCatalog(
        contract_dir=default_contract_dir(),
        snapshot_dir=root,
        snapshot_run_id=run_id,
        max_rows=max_rows,
        max_bytes=max_bytes,
    )


def genuine_fixture_dir() -> Path:
    return Path(__file__).resolve().parent / "fixtures" / "lakeforge"
