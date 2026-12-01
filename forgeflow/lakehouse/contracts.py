"""Load the vendored LakeForge interface and product descriptors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from forgeflow.errors import SnapshotInvalidError
from forgeflow.lakehouse.models import ContractProvenance, DataProductDescriptor, RefusedProduct

EXPECTED_DESCRIPTOR_VERSION = 1
SUPPORTED_PRODUCTS = (
    "fleet.vehicle_activity",
    "operations.site_activity",
    "maintenance.alarm_events",
)


def default_contract_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "contracts" / "lakeforge"


def default_snapshot_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "lakeforge"


def load_provenance(contract_dir: Path) -> ContractProvenance:
    payload = _read_json_object(contract_dir / "PROVENANCE.json")
    return ContractProvenance.model_validate(payload)


def load_interface(contract_dir: Path) -> tuple[tuple[str, ...], tuple[RefusedProduct, ...]]:
    payload = _read_json_object(contract_dir / "interface.json")
    products = payload.get("products")
    refused_rows = payload.get("refused")
    if products != list(SUPPORTED_PRODUCTS):
        raise SnapshotInvalidError("Vendored interface products do not match the supported catalog")
    if not isinstance(refused_rows, list):
        raise SnapshotInvalidError("Vendored interface refused list is invalid")
    refused: list[RefusedProduct] = []
    seen: set[str] = set()
    for row in refused_rows:
        item = RefusedProduct.model_validate(row)
        if item.name in SUPPORTED_PRODUCTS or item.name in seen:
            raise SnapshotInvalidError("Vendored interface refused list is invalid")
        seen.add(item.name)
        refused.append(item)
    return SUPPORTED_PRODUCTS, tuple(refused)


def load_descriptors(contract_dir: Path) -> dict[str, DataProductDescriptor]:
    loaded: dict[str, DataProductDescriptor] = {}
    for name in SUPPORTED_PRODUCTS:
        path = contract_dir / "products" / f"{name}.json"
        descriptor = DataProductDescriptor.model_validate(_read_json_object(path))
        if descriptor.name != name:
            raise SnapshotInvalidError(f"Descriptor {name} does not match its filename")
        if descriptor.version != EXPECTED_DESCRIPTOR_VERSION:
            raise SnapshotInvalidError(
                f"Unsupported descriptor version {descriptor.version} for {name}"
            )
        if descriptor.freshness != "snapshot" or descriptor.classification != "synthetic":
            raise SnapshotInvalidError(f"Descriptor {name} is not a synthetic snapshot product")
        loaded[name] = descriptor
    return loaded


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise SnapshotInvalidError(f"Contract file {path.name} is missing")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SnapshotInvalidError(f"Contract file {path.name} is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise SnapshotInvalidError(f"Contract file {path.name} must be a JSON object")
    return payload
