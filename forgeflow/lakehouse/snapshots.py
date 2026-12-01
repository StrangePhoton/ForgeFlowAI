"""Validate untrusted LakeForge query JSON inside a trusted directory."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from forgeflow.errors import SnapshotInvalidError
from forgeflow.lakehouse.models import (
    COUNT_FIELDS,
    GRAIN_KEYS,
    NULLABLE_STRINGS,
    REQUIRED_STRINGS,
    SNAPSHOT_LIMITATIONS,
    DataProductDescriptor,
    DataProductQueryResult,
    PublicationStatus,
)
from forgeflow.lakehouse.paths import manifest_file, snapshot_file

QUERY_KEYS = ("product", "run_id", "columns", "rows")


def load_query_snapshot(
    *,
    root: Path,
    run_id: str,
    product: str,
    descriptor: DataProductDescriptor,
    contract_commit: str,
    max_bytes: int,
    max_rows: int,
) -> DataProductQueryResult:
    path = snapshot_file(root, run_id, product)
    if not path.is_file():
        raise SnapshotInvalidError(f"Snapshot for {product} is not available")
    if path.suffix.lower() != ".json":
        raise SnapshotInvalidError("Snapshot path is not a JSON file")
    size = path.stat().st_size
    if size > max_bytes:
        raise SnapshotInvalidError("Snapshot exceeds the configured file-size limit")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotInvalidError("Snapshot is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise SnapshotInvalidError("Snapshot must be a JSON object")
    extra = set(payload) - set(QUERY_KEYS)
    missing = [key for key in QUERY_KEYS if key not in payload]
    if extra or missing:
        raise SnapshotInvalidError("Snapshot fields do not match the query contract")
    if payload.get("product") != product:
        raise SnapshotInvalidError("Snapshot product does not match the requested product")
    if payload.get("run_id") != run_id:
        raise SnapshotInvalidError("Snapshot run id does not match the configured run")
    columns = payload.get("columns")
    if columns != descriptor.columns:
        raise SnapshotInvalidError("Snapshot columns do not match the product descriptor")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise SnapshotInvalidError("Snapshot rows must be a list")
    if len(rows) > max_rows:
        raise SnapshotInvalidError("Snapshot exceeds the configured row limit")
    validated = [
        _validate_row(product, run_id, descriptor.columns, row, index)
        for index, row in enumerate(rows)
    ]
    _require_unique_grain(product, validated)
    published_version, publication_status, manifest_consistent = _manifest_fields(
        root, run_id, product, len(validated), descriptor.version
    )
    return DataProductQueryResult(
        product=product,
        run_id=run_id,
        columns=list(descriptor.columns),
        row_count=len(validated),
        rows=validated,
        descriptor_version=descriptor.version,
        published_version=published_version,
        publication_status=publication_status,
        freshness=descriptor.freshness,
        classification=descriptor.classification,
        quality_requirements=list(descriptor.quality_requirements),
        snapshot_sha256=digest,
        manifest_consistent=manifest_consistent,
        contract_commit=contract_commit,
        limitations=list(SNAPSHOT_LIMITATIONS),
    )


def _validate_row(
    product: str,
    run_id: str,
    columns: list[str],
    row: object,
    index: int,
) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise SnapshotInvalidError(f"Snapshot row {index} is not an object")
    if set(row) != set(columns):
        raise SnapshotInvalidError(f"Snapshot row {index} columns do not match the descriptor")
    parsed: dict[str, Any] = {}
    for column in columns:
        parsed[column] = _validate_value(product, run_id, column, row[column], index)
    return parsed


def _validate_value(product: str, run_id: str, column: str, value: object, index: int) -> object:
    if column in COUNT_FIELDS.get(product, ()):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SnapshotInvalidError(f"Snapshot row {index} has an invalid {column}")
        return value
    if column in REQUIRED_STRINGS.get(product, ()):
        if not isinstance(value, str) or not value:
            raise SnapshotInvalidError(f"Snapshot row {index} has an invalid {column}")
        return value
    if column in NULLABLE_STRINGS.get(product, ()):
        if value is not None and not isinstance(value, str):
            raise SnapshotInvalidError(f"Snapshot row {index} has an invalid {column}")
        return value
    if column == "_landing_run_id":
        if not isinstance(value, str) or value != run_id:
            raise SnapshotInvalidError(f"Snapshot row {index} landing run id does not match")
        return value
    if value is not None and not isinstance(value, str | int | float):
        raise SnapshotInvalidError(f"Snapshot row {index} has an invalid {column}")
    return value


def _require_unique_grain(product: str, rows: list[dict[str, Any]]) -> None:
    key = GRAIN_KEYS[product]
    seen: set[str] = set()
    for row in rows:
        ident = str(row[key])
        if ident in seen:
            raise SnapshotInvalidError(f"Snapshot has duplicate {key} values")
        seen.add(ident)


def _manifest_fields(
    root: Path,
    run_id: str,
    product: str,
    row_count: int,
    descriptor_version: int,
) -> tuple[int | None, PublicationStatus, bool | None]:
    path = manifest_file(root, run_id)
    if path is None or not path.is_file():
        return None, "unverified", None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SnapshotInvalidError("Product manifest is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise SnapshotInvalidError("Product manifest must be a JSON object")
    if payload.get("landing_run_id") != run_id:
        raise SnapshotInvalidError("Product manifest run id does not match the snapshot")
    products = payload.get("products")
    if not isinstance(products, dict) or product not in products:
        raise SnapshotInvalidError("Product manifest does not include the requested product")
    entry = products[product]
    if not isinstance(entry, dict):
        raise SnapshotInvalidError("Product manifest entry is invalid")
    published_version = entry.get("version")
    published_rows = entry.get("rows")
    if not isinstance(published_version, int) or isinstance(published_version, bool):
        raise SnapshotInvalidError("Product manifest version is invalid")
    if published_version != descriptor_version:
        raise SnapshotInvalidError("Published product version does not match the descriptor")
    if (
        not isinstance(published_rows, int)
        or isinstance(published_rows, bool)
        or published_rows != row_count
    ):
        raise SnapshotInvalidError("Product manifest row count does not match the snapshot")
    status = payload.get("status")
    if status != "succeeded":
        raise SnapshotInvalidError("Product manifest is not a successful publication")
    return published_version, "succeeded", True
