# LakeForge snapshot integration

ForgeFlow AI consumes **governed JSON snapshots** produced by LakeForge. This is not live streaming, not a real-time query service, and not a production industrial deployment.

LakeForge source stays independent. ForgeFlow does not start Spark or shell out to `lakeforge` on an API request.

## Boundary

| Side | Role |
| --- | --- |
| LakeForge | Producer. `lakeforge product` publishes Delta tables. `lakeforge query` writes `{product, run_id, columns, rows}` JSON. |
| ForgeFlow AI | Consumer. Validates a pinned snapshot directory and serves three read-only MCP tools plus a separate analytics workflow. |

Published products:

- `fleet.vehicle_activity`
- `operations.site_activity`
- `maintenance.alarm_events`

Refused names (deterministic, no file read): `fleet.vehicle_utilization_daily`, `maintenance.failure_events`.

Vehicle ids (`VEH-0001`) and ForgeFlow equipment codes (`CNC-042`) are independent synthetic domains. Do not join them.

## Contract provenance

Vendored files live in `contracts/lakeforge/`. `PROVENANCE.json` records the LakeForge git commit they were copied from. Descriptor version 1, freshness `snapshot`, classification `synthetic`.

Query JSON does **not** contain version, freshness, classification, or publication status. Those fields come from the vendored descriptors and, when present, `manifest.json` next to the query files. If the manifest is missing, publication status is `unverified`.

Quality requirements are publication gates. They do not prove every source row passed every check.

Snapshot SHA-256 is hashed over the consumed file bytes for reproducibility. It is not a signature.

## Generate snapshots from LakeForge

Use an isolated output directory so existing LakeForge `data/` runs are not overwritten. Example, from the LakeForge checkout at the recorded commit, profile `tiny`, seed 42:

```powershell
uv run lakeforge pipeline --profile tiny --seed 42
uv run lakeforge bronze --landing-run data/landing/run_id=<id>
uv run lakeforge silver --bronze-run data/bronze/run_id=<id>
uv run lakeforge quality --silver-run data/silver/run_id=<id>
uv run lakeforge product --silver-run data/silver/run_id=<id> --quality-run data/quality/run_id=<id>
uv run lakeforge query --product fleet.vehicle_activity --products-run data/products/run_id=<id>
uv run lakeforge query --product operations.site_activity --products-run data/products/run_id=<id>
uv run lakeforge query --product maintenance.alarm_events --products-run data/products/run_id=<id>
```

Copy only the three query JSON files and `manifest.json` into `tests/fixtures/lakeforge/run_id=<id>/`. Do not copy Delta tables, Spark warehouses, or database dumps.

The committed lab fixtures use run id `product-tiny` from a tiny seed-42 export. Regeneration evidence is in `tests/fixtures/lakeforge/GENERATION.json`.

## Configure ForgeFlow

```
LAKEFORGE_CONTRACT_DIR=contracts/lakeforge
LAKEFORGE_SNAPSHOT_DIR=tests/fixtures/lakeforge
LAKEFORGE_SNAPSHOT_RUN_ID=product-tiny
LAKEFORGE_MAX_ROWS=10000
LAKEFORGE_MAX_BYTES=2000000
```

The snapshot directory is an operator-trusted configuration boundary. File contents are still untrusted. The jail rejects `..`, UNC paths, drive escapes, and symlink targets outside the root. It does not protect against a malicious OS administrator or concurrent hostile filesystem mutation.

Compose mounts those directories read-only into the API container.

## Demo

1. Start Compose and seed as in the README.
2. Sign in as `engineer` / `engineer-dev`.
3. Open **Operational analytics**.
4. Run Fleet activity, Site activity, and Maintenance alarms.

Expected tiny seed-42 facts:

- `VEH-0001` has the highest recorded `alarm_count` (2).
- `SITE-ALPHA` has more recorded alarms than `SITE-BRAVO`.
- Five recorded alarm events.

The CNC-042 investigation and approval path is unchanged and must not create work orders from analytics.

## Tests

| Kind | Location | Needs LakeForge checkout? |
| --- | --- | --- |
| Unit | `tests/unit/test_lakeforge_catalog.py` | No. Synthetic tmp fixtures. |
| Contract | `tests/contract/test_lakeforge_exports.py` | No. Committed CLI exports. |
| Cross-repo | `tests/contract/test_lakeforge_live.py` | Yes. Set `LAKEFORGE_ROOT`. |

`python -m evals` runs CNC-042 scenarios plus three LakeForge analytics scenarios against the committed snapshot.
