"""Retrieval over fictional manuals. No paid embedding API."""

import math

import pytest
from forgeflow.domain.seed.constants import CNC_CODE, DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.mcp.schemas import SEARCH_DOCUMENTATION
from forgeflow.retrieval.corpus import load_sample_manuals, manuals_index
from forgeflow.retrieval.embeddings import HashedEmbeddingProvider, cosine_similarity, has_terms
from forgeflow.retrieval.search.hits import SearchHit, in_equipment_scope
from forgeflow.retrieval.search.memory import IndexedChunk, InMemoryDocumentIndex
from forgeflow.services.snapshot import InMemoryIndustrialReader

CNC_QUERY = "CNC-042 cooling coolant overheating TEMP_HIGH spindle temperature"
PUMP_CODE = "PUMP-AX200"


def _chunk(
    embedder: HashedEmbeddingProvider, path: str, content: str, codes: list[str]
) -> IndexedChunk:
    hit = SearchHit(
        document_id=path,
        title=path,
        source_path=path,
        content=content,
        score=0.0,
        equipment_codes=codes,
        chunk_index=0,
    )
    return IndexedChunk(hit=hit, embedding=embedder.embed_documents([content])[0])


class _FixedQueryEmbedder(HashedEmbeddingProvider):
    """Returns a constructed query vector so tests control similarities exactly."""

    def __init__(self, query_vector: list[float]) -> None:
        self._query_vector = query_vector

    def embed_query(self, text: str) -> list[float]:
        return list(self._query_vector)


def _unit_chunk(path: str, similarity: float, *, chunk_index: int = 0) -> IndexedChunk:
    """Two-dimensional unit vector whose cosine with ``[1, 0]`` is exactly ``similarity``."""
    hit = SearchHit(
        document_id=path,
        title=path,
        source_path=path,
        content=path,
        score=0.0,
        equipment_codes=[CNC_CODE],
        chunk_index=chunk_index,
    )
    return IndexedChunk(hit=hit, embedding=[similarity, math.sqrt(1.0 - similarity**2)])


def _constructed_index(chunks: list[IndexedChunk]) -> InMemoryDocumentIndex:
    return InMemoryDocumentIndex(chunks, embedder=_FixedQueryEmbedder([1.0, 0.0]))


def test_sample_manuals_include_cnc_cooling() -> None:
    titles = {item.title for item in load_sample_manuals()}
    assert "FX-400 Coolant Loop Service Manual" in titles


@pytest.mark.asyncio
async def test_cnc_query_retrieves_cooling_manual() -> None:
    index = manuals_index()
    hits = await index.search(CNC_QUERY, equipment_id=CNC_CODE, limit=3)
    assert hits
    assert any("cnc-042-cooling.md" in hit.source_path for hit in hits)
    assert any("coolant" in hit.content.lower() for hit in hits)


@pytest.mark.asyncio
async def test_scoped_search_returns_only_that_equipment() -> None:
    index = manuals_index()
    hits = await index.search(CNC_QUERY, equipment_id=CNC_CODE, limit=5)
    assert hits
    assert all(CNC_CODE in hit.equipment_codes for hit in hits)
    assert all("cnc-042-cooling.md" in hit.source_path for hit in hits)


@pytest.mark.asyncio
async def test_cooling_words_do_not_leak_cnc_manual_into_pump_scope() -> None:
    index = manuals_index()
    hits = await index.search(CNC_QUERY, equipment_id=PUMP_CODE, limit=5)
    assert [hit.source_path for hit in hits] == ["sample_data/manuals/pump-ax200-seals.md"]


@pytest.mark.asyncio
async def test_unknown_equipment_returns_no_hits() -> None:
    index = manuals_index()
    assert await index.search(CNC_QUERY, equipment_id="PRESS-NOPE-99", limit=5) == []


@pytest.mark.asyncio
async def test_unscoped_search_ranks_whole_corpus() -> None:
    index = manuals_index()
    hits = await index.search(CNC_QUERY, limit=20)
    paths = {hit.source_path for hit in hits}
    assert len(paths) == 3
    scores = [hit.score for hit in hits]
    assert scores == sorted(scores, reverse=True)
    assert "cnc-042-cooling.md" in hits[0].source_path


@pytest.mark.asyncio
async def test_score_is_plain_cosine_similarity() -> None:
    embedder = HashedEmbeddingProvider()
    manuals = load_sample_manuals()
    cnc = next(item for item in manuals if CNC_CODE in item.equipment_codes)
    expected = {
        index: round(
            cosine_similarity(
                embedder.embed_query(CNC_QUERY), embedder.embed_documents([chunk])[0]
            ),
            6,
        )
        for index, chunk in enumerate(cnc.chunks)
    }
    hits = await manuals_index(embedder).search(CNC_QUERY, equipment_id=CNC_CODE, limit=5)
    assert {hit.chunk_index: hit.score for hit in hits} == expected
    assert all(-1.0 <= hit.score <= 1.0 for hit in hits)


@pytest.mark.asyncio
async def test_filter_applies_before_ranking_and_limit() -> None:
    embedder = HashedEmbeddingProvider()
    decoy_text = "spindle coolant overheating alarm"
    index = InMemoryDocumentIndex(
        [
            _chunk(embedder, "decoy-a.md", decoy_text, ["OTHER-1"]),
            _chunk(embedder, "decoy-b.md", decoy_text, ["OTHER-2"]),
            _chunk(embedder, "target.md", "mechanical seal leakage", [PUMP_CODE]),
        ],
        embedder=embedder,
    )
    hits = await index.search(decoy_text, equipment_id=PUMP_CODE, limit=1)
    assert [hit.source_path for hit in hits] == ["target.md"]
    assert hits[0].score < 0.5


@pytest.mark.asyncio
async def test_ranking_uses_unrounded_similarity() -> None:
    # Both similarities round to 0.5 at SCORE_DECIMALS; ranking on the rounded value would
    # fall through to the path tie-break and put the lower-similarity chunk first.
    index = _constructed_index(
        [_unit_chunk("a-lower.md", 0.5000001), _unit_chunk("b-higher.md", 0.5000004)]
    )
    hits = await index.search("coolant", equipment_id=CNC_CODE, limit=5)
    assert [hit.source_path for hit in hits] == ["b-higher.md", "a-lower.md"]
    assert [hit.score for hit in hits] == [0.5, 0.5]
    top = await index.search("coolant", equipment_id=CNC_CODE, limit=1)
    assert [hit.source_path for hit in top] == ["b-higher.md"]


@pytest.mark.asyncio
async def test_exact_ties_break_on_source_path_then_chunk_index() -> None:
    index = _constructed_index(
        [
            _unit_chunk("b.md", 0.7),
            _unit_chunk("a.md", 0.7, chunk_index=1),
            _unit_chunk("a.md", 0.7, chunk_index=0),
        ]
    )
    hits = await index.search("coolant", equipment_id=CNC_CODE, limit=5)
    assert [(hit.source_path, hit.chunk_index) for hit in hits] == [
        ("a.md", 0),
        ("a.md", 1),
        ("b.md", 0),
    ]
    top_two = await index.search("coolant", equipment_id=CNC_CODE, limit=2)
    assert [(hit.source_path, hit.chunk_index) for hit in top_two] == [("a.md", 0), ("a.md", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (0, ["c.md"]),
        (1, ["c.md"]),
        (2, ["c.md", "b.md"]),
        (3, ["c.md", "b.md", "a.md"]),
        (10, ["c.md", "b.md", "a.md"]),
    ],
)
async def test_limit_boundaries(limit: int, expected: list[str]) -> None:
    index = _constructed_index(
        [_unit_chunk("a.md", 0.1), _unit_chunk("b.md", 0.2), _unit_chunk("c.md", 0.3)]
    )
    hits = await index.search("coolant", equipment_id=CNC_CODE, limit=limit)
    assert [hit.source_path for hit in hits] == expected


@pytest.mark.asyncio
async def test_generic_documents_only_appear_in_unscoped_search() -> None:
    embedder = HashedEmbeddingProvider()
    index = InMemoryDocumentIndex(
        [
            _chunk(embedder, "generic-safety.md", "lockout tagout safety coolant", []),
            _chunk(embedder, "cnc.md", "coolant loop strainer", [CNC_CODE]),
        ],
        embedder=embedder,
    )
    scoped = await index.search("coolant", equipment_id=CNC_CODE, limit=5)
    unscoped = await index.search("coolant", limit=5)
    assert [hit.source_path for hit in scoped] == ["cnc.md"]
    assert {hit.source_path for hit in unscoped} == {"generic-safety.md", "cnc.md"}


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   ", "!!! ???"])
async def test_queries_without_terms_return_no_hits(query: str) -> None:
    assert has_terms(query) is False
    assert await manuals_index().search(query, equipment_id=CNC_CODE) == []
    assert await manuals_index().search(query) == []


def test_scope_predicate() -> None:
    assert in_equipment_scope([CNC_CODE], CNC_CODE) is True
    assert in_equipment_scope([PUMP_CODE], CNC_CODE) is False
    assert in_equipment_scope([], CNC_CODE) is False
    assert in_equipment_scope([], None) is True
    assert in_equipment_scope([PUMP_CODE], None) is True


@pytest.mark.asyncio
async def test_search_documentation_mcp_tool() -> None:
    reader = InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))
    gateway = build_tool_gateway(reader)
    result = await gateway.call(
        SEARCH_DOCUMENTATION,
        {"query": "CNC-042 coolant strainer inspection", "equipment_id": CNC_CODE, "limit": 3},
    )
    assert result["count"] >= 1
    paths = [item["source_path"] for item in result["items"]]
    assert all("cnc-042-cooling.md" in path for path in paths)
