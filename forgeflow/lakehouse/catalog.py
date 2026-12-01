"""Allowlisted LakeForge product catalog with a pinned snapshot directory."""

from __future__ import annotations

from pathlib import Path

from forgeflow.config import Settings
from forgeflow.errors import NotFoundError, ProductRefusedError, SnapshotInvalidError
from forgeflow.lakehouse.contracts import (
    EXPECTED_DESCRIPTOR_VERSION,
    default_contract_dir,
    default_snapshot_dir,
    load_descriptors,
    load_interface,
    load_provenance,
)
from forgeflow.lakehouse.models import (
    SNAPSHOT_LIMITATIONS,
    DataProductDescribeResult,
    DataProductDescriptor,
    DataProductListResult,
    DataProductQueryResult,
    DataProductSummary,
    RefusedProduct,
)
from forgeflow.lakehouse.paths import require_run_id, resolve_trusted_dir, snapshot_file
from forgeflow.lakehouse.snapshots import load_query_snapshot


class DataProductCatalog:
    """Read-only consumer of vendored contracts and operator-pinned snapshots."""

    def __init__(
        self,
        *,
        contract_dir: Path,
        snapshot_dir: Path | None,
        snapshot_run_id: str | None,
        max_rows: int,
        max_bytes: int,
    ) -> None:
        self._contract_dir = contract_dir
        self._provenance = load_provenance(contract_dir)
        products, refused = load_interface(contract_dir)
        self._products = products
        self._refused = {item.name: item.reason for item in refused}
        self._refused_items = refused
        self._descriptors = load_descriptors(contract_dir)
        self._snapshot_dir = snapshot_dir
        self._snapshot_run_id = require_run_id(snapshot_run_id) if snapshot_run_id else None
        self._max_rows = max_rows
        self._max_bytes = max_bytes

    @classmethod
    def from_settings(cls, settings: Settings) -> DataProductCatalog:
        contract_dir = settings.lakeforge_contract_dir or default_contract_dir()
        configured_snapshots = settings.lakeforge_snapshot_dir or default_snapshot_dir()
        snapshot_dir: Path | None
        try:
            snapshot_dir = resolve_trusted_dir(configured_snapshots, label="Snapshot")
        except SnapshotInvalidError:
            snapshot_dir = None
        try:
            resolved_contracts = resolve_trusted_dir(contract_dir, label="Contract")
        except SnapshotInvalidError:
            resolved_contracts = contract_dir
        return cls(
            contract_dir=resolved_contracts,
            snapshot_dir=snapshot_dir,
            snapshot_run_id=settings.lakeforge_snapshot_run_id,
            max_rows=settings.lakeforge_max_rows,
            max_bytes=settings.lakeforge_max_bytes,
        )

    @property
    def contract_commit(self) -> str:
        return self._provenance.source_commit

    @property
    def snapshot_run_id(self) -> str | None:
        return self._snapshot_run_id

    def list_products(self) -> DataProductListResult:
        items = [
            DataProductSummary(
                name=descriptor.name,
                domain=descriptor.domain,
                version=descriptor.version,
                description=descriptor.description,
                freshness=descriptor.freshness,
                classification=descriptor.classification,
                snapshot_available=self._snapshot_exists(descriptor.name),
                snapshot_run_id=self._snapshot_run_id
                if self._snapshot_exists(descriptor.name)
                else None,
            )
            for descriptor in self._descriptors.values()
        ]
        return DataProductListResult(
            count=len(items),
            items=items,
            refused=[
                RefusedProduct(name=name, reason=reason) for name, reason in self._refused.items()
            ],
            contract_commit=self.contract_commit,
            expected_descriptor_version=EXPECTED_DESCRIPTOR_VERSION,
            snapshot_run_id=self._snapshot_run_id,
        )

    def describe_product(self, product: str) -> DataProductDescribeResult:
        descriptor = self._require_descriptor(product)
        available = self._snapshot_exists(product)
        return DataProductDescribeResult(
            name=descriptor.name,
            domain=descriptor.domain,
            version=descriptor.version,
            description=descriptor.description,
            owner=descriptor.owner,
            freshness=descriptor.freshness,
            classification=descriptor.classification,
            compatibility=descriptor.compatibility,
            quality_requirements=list(descriptor.quality_requirements),
            columns=list(descriptor.columns),
            expected_descriptor_version=EXPECTED_DESCRIPTOR_VERSION,
            snapshot_available=available,
            snapshot_run_id=self._snapshot_run_id if available else None,
            limitations=list(SNAPSHOT_LIMITATIONS),
        )

    def query_product(self, product: str) -> DataProductQueryResult:
        descriptor = self._require_descriptor(product)
        if self._snapshot_dir is None or self._snapshot_run_id is None:
            raise SnapshotInvalidError("Snapshot run is not configured")
        return load_query_snapshot(
            root=self._snapshot_dir,
            run_id=self._snapshot_run_id,
            product=product,
            descriptor=descriptor,
            contract_commit=self.contract_commit,
            max_bytes=self._max_bytes,
            max_rows=self._max_rows,
        )

    def _require_descriptor(self, product: str) -> DataProductDescriptor:
        if product in self._refused:
            raise ProductRefusedError(f"{product} is not published: {self._refused[product]}")
        descriptor = self._descriptors.get(product)
        if descriptor is None:
            raise NotFoundError(f"unknown product {product}")
        return descriptor

    def _snapshot_exists(self, product: str) -> bool:
        if self._snapshot_dir is None or self._snapshot_run_id is None:
            return False
        try:
            path = snapshot_file(self._snapshot_dir, self._snapshot_run_id, product)
        except SnapshotInvalidError:
            return False
        return path.is_file()
