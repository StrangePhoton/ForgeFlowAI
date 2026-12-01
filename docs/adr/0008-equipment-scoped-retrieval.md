# ADR-008: Equipment-scoped retrieval

## Status

Accepted. Addresses audit findings FF-01 and FF-07. Implementation and verification status are tracked in [improvement-history.md](../improvement-history.md).

## Context

The December 2026 engineering audit found that a CNC-042 investigation cited the conveyor-belt and pump-seal manuals as FACT evidence. The seeded corpus contains three source documents split into four chunks. Three causes combined:

- `PgVectorSearcher` ranked every chunk by cosine distance with no equipment predicate, over-fetched `limit * 3` rows, and re-sorted matching chunks first. The in-memory backend added a `+0.2` bonus to matching chunks. Neither backend removed other assets' chunks, so they filled the remaining top-k slots.
- The pgvector backend reported a constant score (`1.0`, or `1.2` for a match) instead of a similarity. The in-memory backend reported cosine similarity plus the bonus. For PUMP-AX200 the two backends returned different orders.
- The investigation node searched with the same cooling vocabulary for every asset, so in the in-memory backend a pump investigation ranked CNC cooling chunks above the pump's own seal guide.

The evaluation harness computed `retrieval_precision` (0.5 for CNC-042) but did not fail the scenario.

Manual text never decided the root cause, but it was presented to operators as evidence and included in the LLM report prompt.

## Decision

- When an equipment code is supplied, both search backends return only chunks whose `equipment_codes` contain that exact code. pgvector applies `chunk_metadata @> '{"equipment_codes": ["<code>"]}'` in the `WHERE` clause, so filtering happens before ranking and `LIMIT`.
- Chunks with no equipment codes are generic documentation. They are visible only to unscoped searches. A scoped search never falls back to generic or other-equipment manuals.
- `score` is cosine similarity on both backends: `1 - cosine_distance` in pgvector, and the dot product of L2-normalized vectors in memory. There is no bonus. Both backends rank on the unrounded value and round the reported score to six decimals only when constructing the returned `SearchHit`. Exact ties break on `source_path`, then `chunk_index`.
- Queries with no hashable tokens return no hits instead of being compared against the embedder's placeholder vector.
- The investigation query is built deterministically from the equipment record, distinct alarm codes, maintenance titles, and the request text. No additional LLM call is made.
- Evaluation scenarios can declare `min_retrieval_precision` and `retrieval_must_exclude`. Both affect `task_completed`.
- The hashed embedding implementation is unchanged.

## Alternatives considered

| Alternative | Why not chosen |
| --- | --- |
| Similarity threshold | Feature-hashed scores are not calibrated, and no labelled relevance data exists from which to choose a cut-off. A threshold still admits other assets' chunks that share tokens with the query. |
| Keep the soft boost with a larger weight | Still lets unrelated chunks fill top-k, and makes the score meaningless. |
| Filter after `LIMIT` (over-fetch and drop) | Can return fewer than k relevant chunks, or none, when other assets dominate the candidate set. |
| Lexical or hybrid retrieval, or a reranker | Adds components without evidence of need on a four-chunk corpus. |
| Local semantic embedding model | Adds a model download and non-trivial CPU cost, and changes CI determinism. Scope, not embedding quality, caused the defect. |
| Include generic documents in scoped search | No generic documents exist in the corpus yet. Including them would make scoped results depend on corpus composition. This can be revisited with an explicit "generic" tag if needed. |

## Consequences

- Investigation evidence cites only manuals tagged with the resolved asset's code. An asset without a manual receives no documentation citations rather than unrelated ones. Scope correctness depends on accurate tags in `sample_data/manuals/catalog.json`.
- Scores share one definition across backends and are numerically comparable for the same query and chunk, within floating-point differences: pgvector stores single-precision vectors, and tests assert parity within `1e-5`. Because pgvector computes distance in single precision and the in-memory backend computes similarity in double precision, scores closer than single-precision error can be ordered differently; bit-for-bit ranking equivalence is not a goal. Scores are not calibrated and are not comparable as relevance measures across different queries.
- Retrieval scope regressions fail CI in two places: the pytest suite (`tests/unit/test_evals.py`, `tests/unit/test_eval_retrieval_gates.py`), and the evaluation step, because `python -m evals` returns exit code 1 when any scenario fails, after writing its reports.
- The `chunk_metadata` containment predicate has no GIN index. At the current corpus size, a sequential scan is exact and inexpensive. A larger corpus would need a GIN index on `chunk_metadata`, and if an approximate vector index (HNSW or IVFFlat) is added, filtered queries must be checked for under-filled results.
- The query is a bag of words from structured data. It cannot express symptoms that are absent from alarms, maintenance titles, and the request text.
