"""Consume genuine LakeForge CLI query exports committed as fixtures."""

from __future__ import annotations

import hashlib
import json

import pytest
from forgeflow.lakehouse.analytics import compute_analytics
from forgeflow.lakehouse.catalog import DataProductCatalog
from forgeflow.lakehouse.contracts import default_contract_dir
from tests.lakeforge_support import ALARMS, FLEET, RUN_ID, SITE, genuine_fixture_dir

pytestmark = pytest.mark.contract


def _catalog() -> DataProductCatalog:
    root = genuine_fixture_dir()
    if not (root / f"run_id={RUN_ID}" / f"{FLEET}.json").is_file():
        pytest.fail("Genuine LakeForge snapshot fixtures are missing")
    return DataProductCatalog(
        contract_dir=default_contract_dir(),
        snapshot_dir=root,
        snapshot_run_id=RUN_ID,
        max_rows=10000,
        max_bytes=2_000_000,
    )


def test_genuine_exports_match_query_contract() -> None:
    catalog = _catalog()
    fleet = catalog.query_product(FLEET)
    sites = catalog.query_product(SITE)
    alarms = catalog.query_product(ALARMS)
    assert fleet.row_count == 4
    assert sites.row_count == 2
    assert alarms.row_count == 5
    assert {row["vehicle_id"] for row in fleet.rows} == {
        "VEH-0001",
        "VEH-0002",
        "VEH-0003",
        "VEH-0004",
    }
    assert fleet.published_version == 1
    assert fleet.publication_status == "succeeded"
    assert fleet.classification == "synthetic"
    assert fleet.freshness == "snapshot"
    veh1 = next(row for row in fleet.rows if row["vehicle_id"] == "VEH-0001")
    assert veh1["alarm_count"] == 2
    assert veh1["event_count"] == 20


def test_genuine_checksum_matches_file_bytes() -> None:
    catalog = _catalog()
    snapshot = catalog.query_product(FLEET)
    raw = (genuine_fixture_dir() / f"run_id={RUN_ID}" / f"{FLEET}.json").read_bytes()
    assert snapshot.snapshot_sha256 == hashlib.sha256(raw).hexdigest()
    document = json.loads(raw.decode("utf-8"))
    assert set(document) == {"product", "run_id", "columns", "rows"}


def test_genuine_fleet_ranking() -> None:
    snapshot = _catalog().query_product(FLEET)
    _summary, _findings, rankings, _dist = compute_analytics("fleet_activity", snapshot)
    assert rankings[0].entity_id == "VEH-0001"
    assert rankings[0].alarm_count == 2
