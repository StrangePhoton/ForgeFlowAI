# Engineering Improvement History

This document records engineering improvements made in response to the December 2026 engineering audit of ForgeFlow AI. Each entry identifies the audit finding, the problem and its root cause, the implemented correction, the evidence used to validate it, and the limitations that remain.

Milestone documentation and earlier ADRs describe the system as it was built at the time and are not rewritten. Where an improvement changes an earlier design, the new decision is recorded in a new ADR.

Finding IDs (for example `FF-01`) are stable identifiers assigned by the audit. Work-package numbers are retained as secondary traceability metadata.

## Status definitions

| Status | Meaning |
| --- | --- |
| Implemented and verified | The change is implemented, and the tests and evaluations that cover it were executed and passed. The verification record names the environment and date. |
| Implemented, verification outstanding | The change is implemented, but at least one relevant verification path has not been exercised. The gap is named in the entry. |
| Planned | Scheduled on the improvement roadmap; not implemented. |
| Deferred | Accepted as valid; intentionally not scheduled. |
| Unsupported | Intentionally outside the supported design. |

"Implemented" refers to the source tree described by the verification record. It does not imply that a change has been released; the project has no release process (see [SECURITY.md](../SECURITY.md)).

## Summary

| Finding | Improvement | Status | Work package |
| --- | --- | --- | --- |
| FF-01 | Equipment-scoped documentation retrieval | Implemented, verification outstanding (HTTP-to-pgvector path, Compose stack) | 1 |
| FF-07 | Retrieval precision and prohibited-source evaluation gates | Implemented and verified | 1 |
| FF-02 | Serialized approve and reject decisions | Planned | 2 |
| FF-03 | Maker-checker policy for manager and admin self-approval | Planned | 2 |
| FF-04 | Approval queue integrity and approver identity | Planned | 2 |
| XR-01 | Drift detection for vendored LakeForge contracts | Planned | 4 |
| FF-05 | Checkpointer consistency with the persistent workflow store | Planned | 6 |
| FF-06 | Rejection of the insecure default authentication secret at runtime | Planned | 6 |
| FF-09 | Reproducible Python dependencies and pinned base image | Planned | 7 |
| FF-08, FF-10 to FF-13, XR-03, XR-04 | Pagination, tool-failure envelope, metric label fallback, wording, accessibility, analytics gateway surface, snapshot size check | Deferred | none |

Work packages 3 and 5 of the same audit apply to the HyperSat and LakeForge repositories and are not recorded here. Work package 8 is a final documentation and release-readiness review.

## Equipment-scoped retrieval and evaluation gates (FF-01, FF-07)

Work package 1. Decision record: [ADR-008](adr/0008-equipment-scoped-retrieval.md). Technical description: [Equipment-Scoped Retrieval and Evaluation Architecture](learning/retrieval-scoping.md).

### Problem

A CNC-042 investigation cited the conveyor-belt and pump-seal manuals as FACT evidence. The seeded corpus contains three source documents split into four chunks, and investigations request five results, so every investigation cited every chunk.

### Root cause

- **Equipment scope was a ranking preference.** The in-memory backend added `+0.2` to matching chunks; the pgvector backend ranked all chunks, over-fetched `limit * 3` rows, and re-sorted matching chunks first. Neither removed chunks for other equipment.
- **The pgvector score was not a similarity.** It was `1.0` for every row, plus `0.2` for a matching code. Together with the different ordering logic, the backends disagreed on PUMP-AX200 rankings.
- **The search query was fixed cooling vocabulary** (`"<code> cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"`) for every asset.
- **The evaluation harness did not gate on retrieval.** It reported precision 0.5 for CNC-042 and still passed the scenario.

Root-cause determination was not affected: `evaluate_evidence` uses telemetry, alarm counts, and maintenance records only. The impact was on cited evidence shown to operators and on the context supplied to the LLM report prompt.

### Correction

- Both backends filter by exact equipment code before ranking and limiting. pgvector applies a JSONB containment predicate (`chunk_metadata @> '{"equipment_codes": ["<code>"]}'`) in the `WHERE` clause.
- Both backends rank on unrounded cosine values and report cosine similarity rounded to six decimals, with exact ties broken by `source_path` and `chunk_index`.
- Unknown equipment codes and queries without hashable tokens return no results.
- Generic (untagged) documents appear only in unscoped searches.
- The investigation query is built deterministically from the equipment record, distinct alarm codes, maintenance titles, and the request text, without an additional model call.
- Evaluation scenarios support `min_retrieval_precision` and `retrieval_must_exclude`, both of which affect `task_completed`.
- `python -m evals` returns exit code 1 when any scenario fails, after writing its reports.

### Corrections identified during documentation review

Two defects in the initial implementation were found while documenting it and corrected before the change was closed.

- **Premature score rounding in the in-memory backend.** The in-memory index sorted on the similarity already rounded to six decimals, while pgvector orders by unrounded distance. Similarities differing by less than `5e-7` were treated as ties and ordered by path, so a lower-similarity chunk could rank first or displace a higher-similarity chunk at the limit. The index now sorts on the unrounded similarity and rounds only when building the returned `SearchHit`. No SQL change was needed. A regression test with constructed similarities of 0.5000004 and 0.5000001 fails under the previous ordering and passes under the corrected one.
- **Evaluation command exit code.** `python -m evals` returned 0 regardless of scenario outcomes, so the CI evaluation step could not fail on its own. It now returns 1 when any scenario has `task_completed` or `approval_policy_compliant` set to false. Reports are written before the exit code is returned. Unexpected errors are not caught. The CI workflow was not changed; its evaluation step runs the command directly without `continue-on-error`, so exit code 1 fails the step.

### Measured search behavior

Search-layer rankings, recorded by calling each backend directly against the seeded corpus with `limit=5`. All scoped rows use the query `"<code> cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"` with `<code>` equal to the scope; this is the query the investigation node used before the change, held fixed so that before and after values are comparable. "Before" values were recorded on base commit `b57a5fe`; "after" values on the modified source tree.

| Scope | Backend | Before | After |
| --- | --- | --- | --- |
| CNC-042 | in-memory | cnc 0.6903, cnc 0.6036, conveyor 0.1780, pump 0.0829 | cnc 0.490290, cnc 0.403604 |
| CNC-042 | pgvector | cnc 1.2, cnc 1.2, conveyor 1.0, pump 1.0 | cnc 0.490290, cnc 0.403604 |
| PUMP-AX200 | in-memory | cnc 0.4511, cnc 0.3700, pump 0.3451, conveyor 0.1780 | pump 0.145111 |
| PUMP-AX200 | pgvector | pump 1.2, cnc 1.0, cnc 1.0, conveyor 1.0 | pump 0.145111 |
| NOPE-1 (unknown) | both | all four chunks | none |

"Before" in-memory scores for matching chunks include the `+0.2` bonus (for example, 0.6903 = 0.4903 + 0.2, and 0.3451 = 0.1451 + 0.2).

For an unscoped search, the after-change result for the same query without an equipment code (`"cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"`) was cnc 0.469486, cnc 0.385077, conveyor 0.185240, pump 0.086306 on both backends. No comparable unscoped measurement was recorded before the change.

### Evaluation results

`python -m evals` with the mock provider, run on the base commit and on the modified source tree.

| Run | Aggregate `retrieval_precision` | CNC-042 precision | PUMP-AX200 precision | Scenarios passing | `task_completion_rate` |
| --- | --- | --- | --- | --- | --- |
| Before | 0.5 | 0.5 (scenario passed) | not measured | 7 of 7 | 1.0 |
| After | 1.0 | 1.0 | 1.0 | 7 of 7 | 1.0 |

- Before the change, the PUMP-AX200 scenario declared no `retrieval_must_include` sources, so the harness produced no precision value for it. The aggregate before value is therefore the CNC-042 value alone. The after value is the mean of the CNC-042 and PUMP-AX200 values.
- `tests/unit/test_eval_retrieval_gates.py::test_gates_detect_original_cross_equipment_defect` re-creates unscoped retrieval under the current scenario definitions and asserts that both gated scenarios fail with precision below 1.0. That test is a reconstruction of the defect, not a historical measurement.
- These results come from deterministic execution with the mock provider on a four-chunk corpus. They demonstrate scope correctness for the gated scenarios; they are not a measure of recall, ranking quality, semantic relevance, or real LLM behavior.

### Verification record

Recorded on 2026-12-01 on Windows, Python virtual environment, against base commit `b57a5fe` plus this change. Integration tests used an isolated, disposable PostgreSQL 16 and pgvector container; no existing database was modified.

| Check | Result |
| --- | --- |
| `ruff check forgeflow apps tests evals` | Passed |
| `ruff format --check forgeflow apps tests evals` | Passed |
| `mypy forgeflow apps evals` | Passed |
| `pytest` (full suite) | 166 passed, 2 failed, 1 skipped |
| `pytest tests/integration/test_pgvector_search.py` (pgvector search and backend parity) | 10 passed |
| Retrieval ordering and evaluation CLI tests (`test_document_search.py`, `test_eval_cli.py`, `test_eval_retrieval_gates.py`, `test_evals.py`, `test_documentation_query.py`) | 46 passed |
| `python -m evals` (default dataset) | Exit code 0; 7 of 7 scenarios completed; aggregate retrieval precision 1.0 |
| `python -m evals` with a temporary dataset containing a prohibited citation | Exit code 1; `latest.json` and `latest.md` written with the failing scenario's note |

- **Failures.** `tests/integration/test_workflow_persistence.py::test_login_uses_seeded_users_table` and `::test_investigation_survives_api_restart` fail with `psycopg.InterfaceError` because psycopg's async mode cannot use the Windows default `ProactorEventLoop`. Both failed identically on the unmodified base commit. They are not resolved by this change.
- **Skipped.** `tests/contract/test_lakeforge_live.py` requires `LAKEFORGE_ROOT`.
- **CI.** The GitHub Actions workflow runs on Ubuntu. Its results are not part of this record; exit-code propagation in CI was assessed by inspecting the workflow, not by observing a run.

### Verification outstanding

- **HTTP-to-pgvector path.** The HTTP integration test uses in-memory checkpoints, which select the in-memory searcher. pgvector-backed investigations were verified through `SessionFactorySearcher` directly. The tests that run the API with `CHECKPOINT_BACKEND=postgres` are the two Windows failures listed above, so the complete HTTP-to-pgvector path was not exercised in this record.
- **Docker Compose stack.** The running Compose stack was not rebuilt or re-seeded with the new code; the console has not been exercised against it.

### Remaining limitations

- There is no similarity threshold; a weakly related chunk for the correct asset is still returned.
- Equipment scope does not guarantee semantic relevance within an asset's manuals.
- The query is a bag of words from structured data and cannot express symptoms absent from alarms, maintenance titles, and the request.
- The two backends compute scores at different floating-point precisions (single precision in pgvector, double precision in memory) and can order scores closer than single-precision error differently (see [Section 5.3](learning/retrieval-scoping.md#53-pgvector-backend-filter-in-the-where-clause) of the technical description). Backend parity is tested for five query and scope combinations.
- The JSONB predicate has no GIN index.
- The CI workflow does not upload evaluation reports as artifacts, so the report from a failed CI evaluation step exists only on the runner.
- A runtime error in `python -m evals` also exits with code 1; the Python traceback distinguishes it from a failed scenario.

### Unsupported by design

- Similarity thresholds on feature-hashed scores.
- Generic or other-equipment documents in scoped searches.
- Case-insensitive or fuzzy equipment-code matching.
