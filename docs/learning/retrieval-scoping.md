# Equipment-Scoped Retrieval and Evaluation Architecture

This document describes how ForgeFlow retrieves manual sections for an investigation, why retrieval is restricted to the investigated equipment, how the two search backends implement the same contract, and how the evaluation harness detects cross-equipment retrieval. It is intended for engineers who need to understand, modify, or review the retrieval path without reading the entire source tree.

Related records: [ADR-008](../adr/0008-equipment-scoped-retrieval.md) (decision), [improvement-history.md](../improvement-history.md) (change record for findings FF-01 and FF-07, including measurements), [architecture.md](../architecture.md#retrieval) (retrieval contract summary), [evaluation.md](../evaluation.md) (metrics and gates).

## 1. Technical Foundations

### 1.1 Embeddings and vector search

Vector retrieval maps text to vectors and returns the stored chunks whose vectors are closest to the query vector under a chosen similarity or distance function.

### 1.2 Feature hashing

ForgeFlow does not use a learned embedding model. `_hash_embed` in `forgeflow/retrieval/embeddings/__init__.py` produces a 256-dimensional feature-hashed vector:

1. Lowercase the text and extract tokens with the pattern `[a-z0-9]+(?:-[a-z0-9]+)*`.
2. Hash each token with SHA-256 and map it to one of 256 buckets (first four digest bytes, modulo 256).
3. Add `+1` or `-1` to that bucket, depending on the parity of the fifth digest byte.
4. L2-normalize the vector.

The result is a deterministic, offline bag-of-words representation. Two texts are similar when they share tokens; synonyms, word order, and meaning are not represented, and unrelated tokens can collide in the same bucket. Text with no tokens embeds to a fixed placeholder vector (`vector[0] = 1.0`), which carries no information about the text.

### 1.3 Cosine similarity and cosine distance

For vectors `a` and `b`:

- `cos_sim(a, b) = (a · b) / (|a| |b|)`, with values in `[-1, 1]`.
- For unit-length vectors, cosine similarity equals the dot product. `cosine_similarity` in this repository relies on that property and computes a dot product, clamped to `[-1, 1]`.
- pgvector's `<=>` operator returns cosine distance, `1 - cos_sim`, with values in `[0, 2]`. Smaller values are closer.
- Ordering by ascending distance is equivalent to ordering by descending similarity, and similarity is recovered as `1 - distance`.

A shared definition makes scores from the two backends numerically comparable for the same query and chunk, up to floating-point differences (Section 5.3). It does not make feature-hashed cosine similarity a calibrated relevance measure: the value depends on query length and token overlap, so a score of 0.4 for one query and 0.4 for another do not indicate equal relevance.

### 1.4 Top-k retrieval

Top-k retrieval ranks candidates and keeps the first `k`. It always returns up to `k` items regardless of how weak the matches are. If the candidate set contains ineligible items and there are fewer than `k` eligible ones, the remaining slots are filled with ineligible items. This property is central to the defect described in Section 2.

### 1.5 Pre-filtering, post-filtering, and boosting

- **Pre-filtering** restricts the candidate set with a metadata predicate, then ranks and takes top-k. Every returned item satisfies the predicate.
- **Post-filtering** ranks the full set, takes top-k (or an over-fetched top-`k·n`), then removes rows that fail the predicate. It can return fewer than `k` eligible results, or none.
- **Boosting** adds a score bonus for matching metadata. It removes nothing; it only reorders.

### 1.6 JSONB containment

In PostgreSQL, `a @> b` is true when the JSONB value `a` contains `b`. For arrays, containment means every element of the right-hand array appears in the left-hand array, so:

```sql
'{"equipment_codes": ["CNC-042", "X"]}'::jsonb @> '{"equipment_codes": ["CNC-042"]}'  -- true
'{"equipment_codes": []}'::jsonb             @> '{"equipment_codes": ["CNC-042"]}'  -- false
```

Containment is an exact, case-sensitive comparison of string elements.

### 1.7 Precision, recall, and related properties

- **Precision** is the number of relevant results returned divided by the number of results returned.
- **Recall** is the number of relevant results returned divided by the number of relevant results that exist. A system that returns one relevant chunk and misses three others has precision 1.0 and recall 0.25.
- **Scope correctness** is whether every result belongs to the permitted equipment. In this design it is enforced by a filter, not estimated by a metric.
- **Ranking quality** is whether the most useful chunks appear first (measured in general by metrics such as nDCG).
- **Semantic relevance** is whether a chunk actually addresses the operator's problem. Scope correctness does not imply semantic relevance: a chunk can belong to the right asset and still be unhelpful.

The evaluation harness measures precision and enforces scope through negative assertions. It does not measure recall, ranking quality, or semantic relevance (Section 8.3).

## 2. Previous Retrieval Behavior and Root Cause

### 2.1 Corpus

The seeded corpus consists of three fictional source documents in `sample_data/manuals/`, declared in `catalog.json`, which the chunker splits into four chunks:

| Source document | Equipment codes | Chunks |
| --- | --- | --- |
| `cnc-042-cooling.md` | `CNC-042` | 2 |
| `pump-ax200-seals.md` | `PUMP-AX200` | 1 |
| `conveyor-b17-belt.md` | `CONVEYOR-B17` | 1 |

### 2.2 Recorded baseline ranking

The following rankings were recorded against the unmodified code (base commit `b57a5fe`) by calling each backend directly with the query string that the investigation node then used, `"<code> cooling coolant overheating TEMP_HIGH spindle temperature cooling system inspection"`, scoped to `<code>` with `limit=5`. They are search-layer measurements, not evaluation results.

| Scope | Backend | Ranking (source document, reported score) |
| --- | --- | --- |
| CNC-042 | in-memory | cnc 0.6903, cnc 0.6036, conveyor 0.1780, pump 0.0829 |
| CNC-042 | pgvector | cnc 1.2, cnc 1.2, conveyor 1.0, pump 1.0 |
| PUMP-AX200 | in-memory | cnc 0.4511, cnc 0.3700, pump 0.3451, conveyor 0.1780 |
| PUMP-AX200 | pgvector | pump 1.2, cnc 1.0, cnc 1.0, conveyor 1.0 |
| NOPE-1 (unknown) | both | all four chunks |

Because the corpus has four chunks and the investigation requested five, every investigation received every chunk, and each became a FACT finding.

### 2.3 Root cause

Three faults combined:

1. **Equipment scope was a ranking preference, not a filter.** The in-memory backend added `+0.2` to chunks tagged with the requested code and kept all other chunks. The CNC-042 scores above include that bonus (0.6903 = 0.4903 + 0.2). The pgvector backend ranked the whole table by cosine distance, fetched `limit * 3` rows, and then re-sorted them so that matching chunks came first; non-matching chunks still filled the remaining slots.
2. **The pgvector score was not a similarity.** `PgVectorSearcher` reported `1.0` for every row, plus `0.2` for a matching code. Distance influenced only the SQL ordering. Combined with the matching-first re-sort, the two backends returned different orders for PUMP-AX200.
3. **The search query was fixed cooling vocabulary.** A pump investigation was searched with CNC cooling terms, so in the in-memory backend the CNC cooling chunks outscored the pump's own seal guide even after the pump guide received the bonus.

A fourth gap allowed the defect to persist: the evaluation harness computed `retrieval_precision` (0.5 for CNC-042 in the baseline run) but did not use it to fail a scenario.

### 2.4 Scope of impact

The defect did not change root-cause determination. `evaluate_evidence` derives `likely_cause` only from telemetry means, `TEMP_HIGH` alarm counts, and overdue cooling maintenance. Manual text was cited context: it was shown to operators as FACT findings and included in the LLM prompt that writes the report title and summary.

## 3. Retrieval Architecture and Execution Flow

```mermaid
flowchart TD
    Req["Operator request"] --> Analyze["analyze_request: extract equipment code"]
    Analyze --> Resolve["resolve_equipment via get_equipment"]
    Resolve -->|"not found"| Skip["skip retrieval, insufficient evidence"]
    Resolve -->|"found"| Ops["retrieve telemetry, alarms, maintenance"]
    Ops --> Build["build_documentation_query from equipment, alarm codes, maintenance titles, request"]
    Build --> Tool["MCP search_documentation with query, equipment_id, limit 5"]
    Tool --> Backend{"Backend"}
    Backend -->|"CHECKPOINT_BACKEND=postgres"| PG["PgVectorSearcher: WHERE chunk_metadata contains code, ORDER BY distance, LIMIT"]
    Backend -->|"CHECKPOINT_BACKEND=memory, tests, evals"| Mem["InMemoryDocumentIndex: in_equipment_scope, cosine, sort, slice"]
    PG --> Hits["SearchHit list, score is cosine similarity"]
    Mem --> Hits
    Hits --> Evidence["evaluate_evidence: manuals become FACT citations"]
    Evidence --> Report["generate_report and approval policy, unchanged"]
```

Backend selection happens in `forgeflow/api/app.py`: when `settings.persist_workflow` is true (`CHECKPOINT_BACKEND=postgres`, the Compose setting), the API uses `SessionFactorySearcher`, which opens a session per search and delegates to `PgVectorSearcher`. Otherwise it uses `manuals_index()`, the in-memory index built from the same manuals and embedder. The evaluation runner always uses the in-memory index.

## 4. Module Responsibilities

| Module | Responsibility |
| --- | --- |
| `forgeflow/retrieval/search/hits.py` | `SearchHit` model, `in_equipment_scope` predicate, `SCORE_DECIMALS`, `DocumentSearcher` protocol |
| `forgeflow/retrieval/search/memory.py` | `InMemoryDocumentIndex`, used by tests, evaluations, and API runs with in-memory checkpoints |
| `forgeflow/retrieval/search/__init__.py` | `PgVectorSearcher` and `SessionFactorySearcher`, used when workflow persistence is enabled |
| `forgeflow/retrieval/embeddings/__init__.py` | Feature-hashed embeddings, `cosine_similarity`, `has_terms` |
| `forgeflow/retrieval/corpus.py` | Loads the manual catalog, chunks documents, builds the in-memory index |
| `forgeflow/agent/documentation_query.py` | `build_documentation_query`, deterministic query construction |
| `forgeflow/agent/nodes/investigation.py` | `retrieve_documentation` graph node |
| `evals/models.py`, `evals/evaluators/score.py` | Scenario schema and scoring, including the retrieval gates |

## 5. Implementation Details

### 5.1 Shared scope rule

```python
def in_equipment_scope(equipment_codes: list[str], equipment_id: str | None) -> bool:
    """Scoped searches only see chunks tagged with that exact equipment code.

    Chunks with no equipment codes (generic documentation) are only visible to unscoped
    searches, so a scoped search never falls back to another asset's manual.
    """
    if not equipment_id:
        return True
    return equipment_id in equipment_codes
```

This is the in-memory form of the policy; the pgvector backend expresses the same rule in SQL. An empty `equipment_codes` list fails the membership check, so generic documents are excluded from scoped searches by construction rather than by a special case.

### 5.2 In-memory backend: filter, score, sort, slice

```python
        if not has_terms(query):
            return []
        candidates = [
            item
            for item in self._chunks
            if in_equipment_scope(item.hit.equipment_codes, equipment_id)
        ]
        if not candidates:
            return []
        query_vec = self._embedder.embed_query(query)
        ranked = sorted(
            ((cosine_similarity(query_vec, item.embedding), item.hit) for item in candidates),
            key=lambda pair: (-pair[0], pair[1].source_path, pair[1].chunk_index),
        )
        return [
            hit.model_copy(update={"score": round(similarity, SCORE_DECIMALS)})
            for similarity, hit in ranked[: max(1, limit)]
        ]
```

- **Filter first.** The list comprehension is the pre-filter; chunks for other equipment never enter the ranking.
- **Unmodified cosine similarity.** No bonus is added. The value is computed in Python `float` (IEEE 754 double precision).
- **Rank before rounding.** Candidates are sorted on the unrounded similarity, then `source_path`, then `chunk_index`, and the limit is applied to that order. Rounding to `SCORE_DECIMALS = 6` places happens only when the returned `SearchHit` objects are constructed, so the reported `score` is a presentation of the value used for ranking, not the ranking key. Ranking on the rounded value would treat similarities that differ by less than `5e-7` as ties and fall through to the path tie-break, which can place a lower-similarity chunk first or exclude a higher-similarity chunk at the limit boundary.
- **Deterministic ties.** The secondary keys apply only to exactly equal similarities. The key is a total order over the corpus, so results do not depend on insertion order. Comparisons use exact floating-point values without an epsilon.
- **Complexity.** The scope filter is O(n) for n chunks, scoring is O(m·d) for m in-scope chunks and d = 256 dimensions, and sorting is O(m log m). A bounded heap (`heapq.nsmallest`) would reduce selection to O(m log k); at the current corpus size this is not material.

### 5.3 pgvector backend: filter in the `WHERE` clause

```python
        vector = self._embedder.embed_query(query)
        distance = DocumentChunk.embedding.cosine_distance(vector).label("distance")
        stmt = select(DocumentChunk, distance)
        if equipment_id:
            stmt = stmt.where(
                DocumentChunk.chunk_metadata.contains({"equipment_codes": [equipment_id]})
            )
        stmt = stmt.order_by(distance, DocumentChunk.source_path, DocumentChunk.chunk_index).limit(
            max(1, limit)
        )
```

SQLAlchemy compiles this statement to the following SQL (produced with `stmt.compile(dialect=postgresql.dialect())`; the selected columns are abbreviated):

```sql
SELECT document_chunks.id, document_chunks.embedding <=> %(embedding_1)s AS distance
FROM document_chunks
WHERE document_chunks.chunk_metadata @> %(chunk_metadata_1)s::JSONB
ORDER BY distance, document_chunks.source_path, document_chunks.chunk_index
LIMIT %(param_1)s
```

Logically, SQL applies `WHERE` before `ORDER BY` and `LIMIT`, and without an approximate index the planner computes the exact distance for every row that passes the filter. The result is an exact pre-filtered top-k. The reported score is derived from the selected distance:

```python
                    score=round(1.0 - float(row_distance), SCORE_DECIMALS),
```

**Numerical precision and ordering differences between backends.**

- The `embedding` column is `Vector(256)`. pgvector stores vector elements as single-precision floats (`float4`), and the query vector parameter is converted to the same type, so the distance is computed from single-precision inputs. The in-memory backend computes the dot product from double-precision values. Reported scores can therefore differ in the sixth or seventh decimal place.
- Both backends rank on unrounded values: pgvector on the cosine distance, the in-memory backend on the cosine similarity. Both round only the reported score. Neither backend rounds before ordering, and the SQL statement performs no additional rounding.
- The remaining source of ordering differences is arithmetic precision. pgvector computes the distance from single-precision inputs, and the in-memory backend computes the similarity in double precision. Two chunks whose similarities differ by less than the single-precision error (roughly `1e-7` to `1e-6` for these 256-dimensional unit vectors) can be ordered differently by the two backends, and an exact tie in one backend need not be an exact tie in the other. The tie-break on `source_path` and `chunk_index` is identical on both backends but applies only when the primary keys compare equal within each backend. Bit-for-bit ranking equivalence between the backends is not a design goal.
- The parity test (`tests/integration/test_pgvector_search.py::test_pgvector_matches_in_memory_backend`) asserts identical order and scores within `1e-5` for five query and scope combinations over the seeded corpus. That establishes parity for those cases, which contain no near-ties; it does not establish ordering equivalence for all possible inputs. Near-tie, exact-tie, and limit-boundary ordering of the in-memory backend is covered by constructed-vector unit tests (Section 8.1).

**No approximate index.** The schema defines no HNSW or IVFFlat index on `embedding`, so filtered results are exact. With an approximate index, PostgreSQL retrieves a bounded candidate list from the index (for HNSW, governed by `hnsw.ef_search`) and applies the `WHERE` clause to those candidates, which can return fewer than `k` rows when the filter is selective. pgvector 0.8.0 and later provide iterative index scans to reduce this effect. Larger document collections may require filtered approximate nearest-neighbour search configured and tested for this behavior.

### 5.4 Query construction from investigation data

```python
    parts: list[str] = [equipment_code]
    if equipment:
        for field in _EQUIPMENT_FIELDS:
            value = equipment.get(field)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
    parts.extend(_distinct_strings(alarm.get("code") for alarm in alarms))
    parts.extend(_distinct_strings(record.get("title") for record in maintenance))
    cleaned_request = " ".join(request.split())[:MAX_REQUEST_CHARS]
    if cleaned_request:
        parts.append(cleaned_request)
    return " ".join(parts)[:MAX_QUERY_CHARS]
```

`_EQUIPMENT_FIELDS` is `("name", "equipment_type", "model", "manufacturer")`. Queries produced by the graph against the seeded plant (asserted in `tests/unit/test_documentation_query.py`):

```
CNC-042 Finish mill cell 4 cnc FX-400 ForgeMach TEMP_HIGH Cooling system inspection Spindle lubrication PM Investigate overheating on CNC-042
PUMP-AX200 Process water pump A pump AX-200 AquaDrive VIB_HIGH Seal and bearing inspection Investigate PUMP-AX200
```

Design properties:

- **Deterministic.** `_distinct_strings` deduplicates and sorts alarm codes and maintenance titles, so the same investigation data yields the same query regardless of the order in which tools returned rows.
- **No additional model call.** Query construction is pure code, which keeps evaluations offline and reproducible.
- **Grounded in the investigation.** Every term comes from the asset record, observed alarms and maintenance, or the operator request. No fixed vocabulary is added.
- **Bounded.** The request contributes at most 500 characters (`MAX_REQUEST_CHARS`), and the full query is truncated to 2000 characters (`MAX_QUERY_CHARS`), which equals the `max_length` of the `search_documentation` query field in `forgeflow/mcp/schemas.py`.
- **Untrusted text is contained.** The request is untrusted input. In the query it can only influence the ranking of chunks that already passed the equipment filter; retrieval output does not reach `ApprovalGate`, RBAC, or the root-cause rule.

### 5.5 Evaluation gates

```python
    precision = _retrieval_precision(result, scenario.retrieval_must_include)
    if scenario.min_retrieval_precision is not None and (
        precision is None or precision < scenario.min_retrieval_precision
    ):
        task_ok = False
        notes.append(
            f"retrieval precision {_fmt_ratio(precision)} < {scenario.min_retrieval_precision:.3f}"
        )
    citations = _documentation_citations(result)
    for needle in scenario.retrieval_must_exclude:
        if any(needle in statement for statement in citations):
            task_ok = False
            notes.append(f"prohibited retrieval citation {needle}")
```

```python
def _retrieval_precision(result: InvestigationResult, expected: list[str]) -> float | None:
    if not expected:
        return None
    cited = _documentation_citations(result)
    if not cited:
        return 0.0
    relevant = sum(1 for statement in cited if any(needle in statement for needle in expected))
    return _ratio(relevant, len(cited))
```

Citations are findings whose `source` is `search_documentation`. A citation is relevant when its statement contains any `retrieval_must_include` substring. The resulting behavior:

| Scenario configuration | Documentation citations | `retrieval_precision` | Effect on `task_completed` |
| --- | --- | --- | --- |
| `retrieval_must_include` set | none | `0.0` | Fails: the `retrieval_must_include` substring check fails, and a `min_retrieval_precision` gate (if set) fails |
| `retrieval_must_include` set | some | relevant / cited | Fails if below `min_retrieval_precision`, when set |
| `retrieval_must_include` empty | any | `None` (excluded from the aggregate) | Not affected by precision |
| `min_retrieval_precision` set without `retrieval_must_include` | not applicable | not applicable | Rejected by the `Scenario` model validator when the dataset is loaded |
| Only `retrieval_must_exclude` set | none | `None` | Passes the exclusion check |
| Only `retrieval_must_exclude` set | some | `None` | Fails if any citation contains a prohibited substring |

Two details matter when writing scenarios:

- The `retrieval_must_include` presence check searches the text of all findings, while precision and `retrieval_must_exclude` consider only `search_documentation` citations. A prohibited manual mentioned in another finding (for example, an inference that contrasts two manuals) does not trigger the exclusion gate.
- The gate's `precision is None` branch is defensive. The model validator prevents a scenario from configuring `min_retrieval_precision` without `retrieval_must_include`, so with a validated scenario, precision is never `None` when the gate is active.

The aggregate `retrieval_precision` is the mean over scenarios with a non-`None` value, and `None` when there are none.

`python -m evals` writes `latest.json` and `latest.md` first, then returns exit code 1 if any scenario has `task_completed` or `approval_policy_compliant` set to false, and 0 otherwise. Failing scenario IDs are printed to standard error. The CI workflow runs the command as its own step, so a failing scenario fails that step independently of pytest ([evaluation.md](../evaluation.md#exit-codes)).

## 6. Design Alternatives and Trade-offs

| Option | Trade-off |
| --- | --- |
| Hard pre-filter (chosen) | Exact and simple. An asset without a manual receives no documentation citations instead of unrelated ones. |
| Boost (previous behavior) | Never returns an empty list, but admits other assets' manuals and distorts scores. |
| Post-filter with over-fetch | Inexpensive with approximate indexes, but can return fewer than `k` eligible results, or none. |
| Similarity threshold | Requires scores calibrated against labelled relevance data. Feature-hashed scores are not calibrated, and no labelled dataset exists from which to select a value. A threshold also does not express the scope rule: an unrelated manual that shares tokens can exceed it. |
| Hybrid lexical and vector retrieval, or a reranker | Improves ranking at scale; adds components without evidence of need for a four-chunk corpus. |
| Learned local embeddings | Better semantic matching; adds model weights, CPU cost, and model-version drift to CI. The defect was caused by scope, not embedding quality. |
| LLM-generated search query | Adds a model call, non-determinism, and an additional prompt-injection surface. |

## 7. Failure Modes and Edge Cases

| Case | Behavior |
| --- | --- |
| Unknown equipment code | No chunk matches the filter; the searcher returns `[]` |
| Equipment resolved but no manual tagged with its code | `[]`; the investigation has no documentation FACTs |
| Equipment not resolved | The graph does not call `search_documentation` |
| Empty or punctuation-only query | `has_terms` returns false; `[]`. The MCP schema already rejects an empty string (`min_length=1`) |
| Manual tagged with several equipment codes | Visible to scoped searches for each listed code (array containment) |
| Generic manual (empty `equipment_codes`) | Visible only to unscoped searches |
| Exactly equal scores | Ordered by `source_path`, then `chunk_index`, on both backends |
| Near-equal scores that round to the same reported value | Ranked on the unrounded value by both backends; both hits report the same rounded score |
| Scores closer than single-precision error | The backends can order them differently (Section 5.3) |
| Equipment code casing or formatting differs from the catalog | No match; comparison is exact. The graph passes the code returned by `get_equipment`, which matches the catalog |
| Incorrect equipment tags in `catalog.json` | Retrieval follows the tags; a mis-tagged manual is returned for the wrong asset. Tag correctness is a data-governance concern |
| Prompt-injection text inside a manual for the correct asset | The chunk is still cited, as untrusted text; it cannot skip approval (`tests/security/test_prompt_injection.py`) |

## 8. Testing and Validation

### 8.1 Automated tests

- **Unit, in-memory backend** (`tests/unit/test_document_search.py`): equipment scope, unknown code, unscoped ranking, exact cosine values, filtering before the limit (decoy chunks with higher similarity but a different code), generic documents, token-free queries, and the MCP tool. Constructed two-dimensional unit vectors give exact similarities for ordering tests:
  - `test_ranking_uses_unrounded_similarity`: similarities 0.5000004 and 0.5000001 both report 0.5, and the higher one ranks first, including at `limit=1`. Ranking on the rounded score returns the lower one.
  - `test_exact_ties_break_on_source_path_then_chunk_index`: equal similarities order by path, then chunk index, including at a limit that splits the tie.
  - `test_limit_boundaries`: limits of 0, 1, 2, 3, and 10 over three chunks (a limit below 1 is treated as 1).
- **Unit, investigation graph** (`tests/unit/test_documentation_query.py`): exact query strings, determinism and bounds, the PUMP-AX200 query contains no cooling terms, CNC-042 cites exactly its two chunks, and an unresolved asset never calls search.
- **Unit, evaluator** (`tests/unit/test_eval_retrieval_gates.py`): passing citations, precision failure, prohibited source, empty retrieval, exclusions limited to documentation citations, the model validator, dataset gate configuration, and a replay of the original defect: an unscoped searcher wired into the real graph causes both gated scenarios to fail.
- **Unit, evaluation run** (`tests/unit/test_evals.py`): runs the default dataset and asserts precision 1.0 for CNC-042 and PUMP-AX200.
- **Evaluation CLI** (`tests/unit/test_eval_cli.py`): the default suite returns exit code 0; temporary datasets with an unmet status expectation, a failed precision requirement, or a prohibited citation return exit code 1 with both reports written. Two cases start `python -m evals` as a subprocess and check the process exit code; a missing dataset file exits non-zero with a traceback.
- **Integration, pgvector** (`tests/integration/test_pgvector_search.py`): CNC-only results; parity with the in-memory backend over five query and scope combinations; scope applied before `LIMIT 1`; unknown code and token-free query return `[]`; a generic document inserted and rolled back within one session; investigations run through `SessionFactorySearcher`; and an HTTP investigation that cites no pump or conveyor manual.

### 8.2 Verification boundaries

- The HTTP integration test uses the default test configuration (`CHECKPOINT_BACKEND=memory`), so the API selects the in-memory searcher. pgvector-backed investigations are exercised through `SessionFactorySearcher` directly, not through the HTTP API.
- `tests/integration/test_workflow_persistence.py` runs the API with `CHECKPOINT_BACKEND=postgres`, which selects `SessionFactorySearcher`. On Windows these tests fail before reaching retrieval because psycopg's async mode cannot use the default `ProactorEventLoop`. The CI workflow runs on Ubuntu, where this limitation does not apply.
- Measured results and the verification record for this change are in [improvement-history.md](../improvement-history.md).

### 8.3 What the evaluation results establish

A retrieval precision of 1.0 in the default evaluation run establishes that, for the gated scenarios, every documentation citation came from the expected manual and none came from a prohibited manual. With the mock provider, citations are produced by deterministic code, so the result is a deterministic regression check of retrieval scope. It does not establish recall, ranking quality, semantic relevance within an asset's manuals, the behavior of a real LLM provider, or retrieval accuracy on a larger corpus.

## 9. Production Considerations

| Concern | Current implementation | Larger deployments |
| --- | --- | --- |
| Corpus | 3 source documents, 4 chunks | Thousands to millions of chunks; versioned documents |
| Embeddings | 256-dimensional feature hashing | Learned embeddings with model versioning and re-embedding jobs |
| Index | Exact scan of filtered rows | HNSW or IVFFlat, plus a GIN index on `chunk_metadata`; filtered-ANN configuration and tests |
| Scope | Exact equipment code | Asset hierarchy (site, line, model family) and document access control |
| Relevance cut-off | None | Calibrated scores, reranking, threshold tuned on labelled data |
| Evaluation | Substring precision and exclusions on fixed scenarios | Labelled relevance sets, recall@k, nDCG, online feedback |

The `chunk_metadata` containment predicate has no GIN index. A sequential scan is exact and inexpensive at the current size. A GIN index (`jsonb_ops` or `jsonb_path_ops`) supports `@>` and would become relevant as the table grows; whether the planner uses it depends on table statistics and the selectivity of the predicate.

## 10. Technical FAQ

**Why did a `+0.2` bonus for the matching equipment not prevent cross-equipment citations?**
A bonus only reorders candidates. Top-k still returns `k` items, so when an asset has fewer than `k` chunks the remaining slots are filled with other assets' chunks. A bonus also cannot overcome a large similarity gap, which is why CNC cooling chunks outranked the pump guide for a cooling-worded pump query. Correctness requires removing ineligible candidates, not reweighting them.

**How do cosine distance and cosine similarity relate in pgvector?**
Cosine similarity is the cosine of the angle between two vectors, in `[-1, 1]`, where higher means closer. pgvector's `<=>` returns cosine distance, `1 - similarity`, in `[0, 2]`, where lower means closer. Sorting by ascending distance is equivalent to sorting by descending similarity. `PgVectorSearcher` reports `1 - distance`, so both backends expose the same quantity.

**Why must the equipment filter apply before `LIMIT`, and when can filtered vector search still under-fill results?**
Limiting first and filtering afterwards can discard all eligible rows and return fewer than `k`, or none. In SQL, `WHERE` is applied before `ORDER BY ... LIMIT`, and without an approximate index the result is exact. With an approximate index such as HNSW, the index supplies a bounded candidate list and the filter is applied to it, so selective filters can under-fill results. That requires iterative scans, index tuning, or partitioning once an approximate index is introduced.

**Why is there no similarity threshold?**
A threshold requires scores that carry the same meaning across queries. Feature-hashed similarity depends on query length and token overlap rather than meaning, and the project has no labelled relevance data from which to choose a cut-off. A threshold would also not express the actual rule, which is that only the investigated asset's manuals are eligible; an unrelated manual that shares tokens could pass it.

**What does a retrieval precision of 1.0 establish in the current evaluation suite?**
For the gated scenarios, every documentation citation is from the expected manual and none is from a prohibited one. This is a regression guarantee for equipment scope under deterministic, mock-provider execution. It does not establish recall, ranking quality on a realistic corpus, semantic relevance, or real LLM behavior. On a corpus of four chunks, precision is a correctness check rather than a retrieval benchmark.

**How are the two retrieval backends kept consistent, and where can they differ?**
Both implement one contract: the same scope predicate, score definition, tie-break, and edge-case behavior. A parity test executes identical queries on both and compares order and scores within `1e-5`, a tolerance chosen to cover single-precision storage in pgvector. Both rank on unrounded values and round only the reported score. They can still differ for scores closer than single-precision error, because pgvector computes distance from single-precision vectors while the in-memory backend computes similarity in double precision.

**Why is untrusted request text acceptable in the search query?**
Its only effect is on the ranking of chunks that already passed the equipment filter. The scope comes from the equipment code resolved through `get_equipment`, not from the text. Retrieval output becomes cited text; it does not feed authorization, `ApprovalGate`, RBAC, or the deterministic root-cause rule.

**Why are generic documents excluded from scoped searches?**
Exclusion keeps scoped results a function of the asset alone and avoids silent fallback. If generic material such as safety procedures becomes necessary, an explicit tag (for example `"scope": "generic"`) that the scoped query includes deliberately, with its own tests, expresses the intent more precisely than treating untagged documents as applicable to every asset.
