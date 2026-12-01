"""LakeForge snapshot consumer validation. No Spark."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from forgeflow.errors import NotFoundError, ProductRefusedError, SnapshotInvalidError
from forgeflow.lakehouse.analytics import compute_analytics
from forgeflow.lakehouse.paths import snapshot_file
from tests.lakeforge_support import (
    ALARMS,
    FLEET,
    RUN_ID,
    SITE,
    alarm_row,
    catalog_for,
    fleet_row,
    site_row,
    write_manifest,
    write_snapshot,
)


def test_list_and_describe_from_vendored_contracts(tmp_path: Path) -> None:
    catalog = catalog_for(tmp_path)
    listed = catalog.list_products()
    names = {item.name for item in listed.items}
    assert names == {FLEET, SITE, ALARMS}
    assert listed.expected_descriptor_version == 1
    assert {item.name for item in listed.refused} == {
        "fleet.vehicle_utilization_daily",
        "maintenance.failure_events",
    }
    described = catalog.describe_product(FLEET)
    assert described.version == 1
    assert described.classification == "synthetic"
    assert described.freshness == "snapshot"
    assert described.snapshot_available is False


def test_refused_and_unknown_products(tmp_path: Path) -> None:
    catalog = catalog_for(tmp_path)
    with pytest.raises(ProductRefusedError, match="no daily grain"):
        catalog.describe_product("fleet.vehicle_utilization_daily")
    with pytest.raises(ProductRefusedError, match="no failure-event product"):
        catalog.query_product("maintenance.failure_events")
    with pytest.raises(NotFoundError, match="unknown product"):
        catalog.query_product("fleet.made_up")


def test_valid_snapshot_and_manifest(tmp_path: Path) -> None:
    rows = [fleet_row("VEH-0002", alarm_count=1), fleet_row("VEH-0001", alarm_count=2)]
    write_snapshot(tmp_path, FLEET, rows)
    write_manifest(
        tmp_path, products={FLEET: {"version": 1, "rows": 2, "table": "fleet_vehicle_activity"}}
    )
    snapshot = catalog_for(tmp_path).query_product(FLEET)
    assert snapshot.row_count == 2
    assert snapshot.published_version == 1
    assert snapshot.publication_status == "succeeded"
    assert snapshot.manifest_consistent is True
    assert len(snapshot.snapshot_sha256) == 64
    assert snapshot.descriptor_version == 1


def test_missing_and_malformed_files(tmp_path: Path) -> None:
    catalog = catalog_for(tmp_path)
    with pytest.raises(SnapshotInvalidError, match="not available"):
        catalog.query_product(FLEET)
    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001")])
    path = tmp_path / f"run_id={RUN_ID}" / f"{FLEET}.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(SnapshotInvalidError, match="not valid JSON"):
        catalog.query_product(FLEET)


def test_schema_and_invalid_values(tmp_path: Path) -> None:
    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001")])
    catalog = catalog_for(tmp_path)
    path = tmp_path / f"run_id={RUN_ID}" / f"{FLEET}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["columns"] = payload["columns"] + ["extra"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SnapshotInvalidError, match="columns"):
        catalog.query_product(FLEET)

    write_snapshot(tmp_path, FLEET, [{**fleet_row("VEH-0001"), "alarm_count": -1}])
    with pytest.raises(SnapshotInvalidError, match="alarm_count"):
        catalog.query_product(FLEET)

    write_snapshot(tmp_path, FLEET, [{**fleet_row("VEH-0001"), "vehicle_id": None}])
    with pytest.raises(SnapshotInvalidError, match="vehicle_id"):
        catalog.query_product(FLEET)

    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001"), fleet_row("VEH-0001", alarm_count=3)])
    with pytest.raises(SnapshotInvalidError, match="duplicate"):
        catalog.query_product(FLEET)


def test_run_id_mismatch_and_manifest_inconsistency(tmp_path: Path) -> None:
    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001")])
    path = tmp_path / f"run_id={RUN_ID}" / f"{FLEET}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["run_id"] = "other"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SnapshotInvalidError, match="run id"):
        catalog_for(tmp_path).query_product(FLEET)

    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001")])
    write_manifest(
        tmp_path, products={FLEET: {"version": 1, "rows": 99, "table": "fleet_vehicle_activity"}}
    )
    with pytest.raises(SnapshotInvalidError, match="row count"):
        catalog_for(tmp_path).query_product(FLEET)


def test_file_size_and_row_limits(tmp_path: Path) -> None:
    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001"), fleet_row("VEH-0002")])
    with pytest.raises(SnapshotInvalidError, match="row limit"):
        catalog_for(tmp_path, max_rows=1).query_product(FLEET)
    with pytest.raises(SnapshotInvalidError, match="file-size"):
        catalog_for(tmp_path, max_bytes=20).query_product(FLEET)


def test_path_traversal_rejected(tmp_path: Path) -> None:
    catalog = catalog_for(tmp_path)
    with pytest.raises(NotFoundError):
        catalog.query_product("../secret")
    with pytest.raises(SnapshotInvalidError):
        snapshot_file(tmp_path, RUN_ID, "..\\Windows\\win.ini")
    with pytest.raises(SnapshotInvalidError):
        snapshot_file(tmp_path, RUN_ID, "/etc/passwd")
    with pytest.raises(SnapshotInvalidError):
        snapshot_file(tmp_path, "C:Windows", FLEET)


def test_unc_and_drive_escape(tmp_path: Path) -> None:
    with pytest.raises(SnapshotInvalidError):
        snapshot_file(tmp_path, RUN_ID, "\\\\server\\share\\file.json")
    outside = tmp_path.parent / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    with pytest.raises(SnapshotInvalidError):
        snapshot_file(tmp_path, RUN_ID, str(outside))


def test_symlink_escape_rejected(tmp_path: Path) -> None:
    outside = tmp_path.parent / "secret.json"
    outside.write_text("{}", encoding="utf-8")
    run_dir = tmp_path / f"run_id={RUN_ID}"
    run_dir.mkdir()
    link = run_dir / f"{FLEET}.json"
    try:
        os.symlink(outside, link)
    except OSError as exc:
        pytest.skip(f"symlink not permitted: {exc}")
    with pytest.raises(SnapshotInvalidError):
        catalog_for(tmp_path).query_product(FLEET)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive-qualified path case")
def test_windows_drive_qualified_rejected(tmp_path: Path) -> None:
    with pytest.raises(SnapshotInvalidError):
        snapshot_file(tmp_path, RUN_ID, "C:\\Windows\\win.ini")


def test_unverified_without_manifest(tmp_path: Path) -> None:
    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001")])
    snapshot = catalog_for(tmp_path).query_product(FLEET)
    assert snapshot.published_version is None
    assert snapshot.publication_status == "unverified"
    assert snapshot.manifest_consistent is None


def test_checksum_is_reproducible(tmp_path: Path) -> None:
    write_snapshot(tmp_path, FLEET, [fleet_row("VEH-0001")])
    first = catalog_for(tmp_path).query_product(FLEET).snapshot_sha256
    second = catalog_for(tmp_path).query_product(FLEET).snapshot_sha256
    assert first == second


def test_deterministic_fleet_tie_break(tmp_path: Path) -> None:
    write_snapshot(
        tmp_path,
        FLEET,
        [fleet_row("VEH-0002", alarm_count=2), fleet_row("VEH-0001", alarm_count=2)],
    )
    snapshot = catalog_for(tmp_path).query_product(FLEET)
    _summary, _findings, rankings, _dist = compute_analytics("fleet_activity", snapshot)
    assert [item.entity_id for item in rankings] == ["VEH-0001", "VEH-0002"]


def test_site_and_alarm_analytics(tmp_path: Path) -> None:
    write_snapshot(
        tmp_path,
        SITE,
        [
            site_row("SITE-BRAVO", "Site Bravo", alarm_count=2),
            site_row("SITE-ALPHA", "Site Alpha", alarm_count=3),
        ],
    )
    write_snapshot(
        tmp_path,
        ALARMS,
        [
            alarm_row("A-1", "VEH-0001", code="OVERHEAT", severity="high"),
            alarm_row("A-2", "VEH-0001", code="LOW_FUEL", severity="low"),
            alarm_row("A-3", "VEH-0002", code="OVERHEAT", severity="high"),
        ],
    )
    sites = catalog_for(tmp_path).query_product(SITE)
    summary, _findings, rankings, _dist = compute_analytics("site_activity", sites)
    assert rankings[0].entity_id == "SITE-ALPHA"
    assert "SITE-ALPHA" in summary
    alarms = catalog_for(tmp_path).query_product(ALARMS)
    alarm_summary, findings, ranked, dist = compute_analytics("maintenance_alarms", alarms)
    assert "VEH-0001" in alarm_summary
    assert ranked[0].entity_id == "VEH-0001"
    assert any(item.name == "high" and item.count == 2 for item in dist)
    assert any("OVERHEAT" in item.statement for item in findings)
    assert "will fail" not in alarm_summary.lower()
    assert "root cause" not in alarm_summary.lower()
