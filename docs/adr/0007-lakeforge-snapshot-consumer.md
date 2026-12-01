# ADR-007: LakeForge snapshot consumer

## Status

Accepted (implemented in Milestone 18).

## Context

LakeForge publishes industrial data products as Delta tables and a governed query CLI that writes JSON files. ForgeFlow AI needs a consumer-side integration that does not import Spark, start Java, or call LakeForge at request time. MCP tool timeouts are 15 seconds. The existing investigation graph is equipment-code-centric and can propose `create_work_order`.

## Decision

ForgeFlow consumes **pinned snapshot files** produced offline by `lakeforge query`.

- Vendor LakeForge `interface.json` and product descriptors with a recorded source commit.
- Pin `LAKEFORGE_SNAPSHOT_DIR` and `LAKEFORGE_SNAPSHOT_RUN_ID` in operator configuration. Do not pick the latest directory by mtime.
- Expose `list_data_products`, `describe_data_product`, and `query_data_product` on an in-process MCP server `forgeflow-data-products`.
- Run operational analytics on a separate read-only LangGraph workflow and `POST /api/v1/analytics`. That workflow cannot invoke `create_work_order`.
- Treat snapshot bytes as untrusted data. SHA-256 is a reproducibility checksum, not an authenticity proof.

## Consequences

- Default CI never needs Java, Spark, or a LakeForge checkout.
- Snapshots go stale until an operator re-exports them. That matches descriptor freshness `snapshot`.
- Vehicle identifiers are not joined to ForgeFlow equipment codes.
- A live query service remains out of scope.
