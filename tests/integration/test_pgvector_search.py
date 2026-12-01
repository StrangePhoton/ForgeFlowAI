"""pgvector search over ingested fictional manuals."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from forgeflow.agent.policies import ApprovalGate
from forgeflow.agent.providers.mock import MockLLMProvider
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.config import get_settings
from forgeflow.db.session import Database
from forgeflow.domain.models import Document, DocumentChunk
from forgeflow.domain.seed.constants import CNC_CODE, DEMO_CLOCK
from forgeflow.domain.seed.generate import PlantSnapshot, generate_plant
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.retrieval.corpus import manuals_index
from forgeflow.retrieval.embeddings import HashedEmbeddingProvider
from forgeflow.retrieval.search import PgVectorSearcher, SessionFactorySearcher
from forgeflow.services.snapshot import InMemoryIndustrialReader

PUMP_CODE = "PUMP-AX200"
CNC_QUERY = "CNC-042 cooling coolant overheating TEMP_HIGH spindle temperature"
SCORE_TOLERANCE = 1e-5


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pgvector_search_returns_only_cnc_manual(
    require_postgres: None, seeded_plant: PlantSnapshot
) -> None:
    del seeded_plant
    database = Database(get_settings())
    try:
        async with database.session_factory() as session:
            hits = await PgVectorSearcher(session).search(
                "CNC-042 cooling coolant TEMP_HIGH strainer",
                equipment_id=CNC_CODE,
                limit=5,
            )
        assert hits
        assert all("cnc-042-cooling.md" in hit.source_path for hit in hits)
    finally:
        await database.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "equipment_id"),
    [
        (CNC_QUERY, CNC_CODE),
        (CNC_QUERY, PUMP_CODE),
        (CNC_QUERY, None),
        ("belt tracking idler", None),
        ("mechanical seal leakage vibration", PUMP_CODE),
    ],
)
async def test_pgvector_matches_in_memory_backend(
    require_postgres: None,
    seeded_plant: PlantSnapshot,
    query: str,
    equipment_id: str | None,
) -> None:
    del seeded_plant
    memory_hits = await manuals_index().search(query, equipment_id=equipment_id, limit=20)
    database = Database(get_settings())
    try:
        async with database.session_factory() as session:
            pg_hits = await PgVectorSearcher(session).search(
                query, equipment_id=equipment_id, limit=20
            )
    finally:
        await database.dispose()
    assert [(hit.source_path, hit.chunk_index) for hit in pg_hits] == [
        (hit.source_path, hit.chunk_index) for hit in memory_hits
    ]
    for pg_hit, memory_hit in zip(pg_hits, memory_hits, strict=True):
        assert abs(pg_hit.score - memory_hit.score) <= SCORE_TOLERANCE
        assert -1.0 <= pg_hit.score <= 1.0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pgvector_scope_filters_before_limit_and_unknown_is_empty(
    require_postgres: None, seeded_plant: PlantSnapshot
) -> None:
    del seeded_plant
    database = Database(get_settings())
    try:
        async with database.session_factory() as session:
            searcher = PgVectorSearcher(session)
            pump = await searcher.search(CNC_QUERY, equipment_id=PUMP_CODE, limit=1)
            unknown = await searcher.search(CNC_QUERY, equipment_id="PRESS-NOPE-99", limit=5)
            no_terms = await searcher.search("!!!", equipment_id=CNC_CODE, limit=5)
    finally:
        await database.dispose()
    assert [hit.source_path for hit in pump] == ["sample_data/manuals/pump-ax200-seals.md"]
    assert unknown == []
    assert no_terms == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pgvector_generic_documents_only_in_unscoped_search(
    require_postgres: None, seeded_plant: PlantSnapshot
) -> None:
    del seeded_plant
    content = "Generic lockout tagout procedure before opening any coolant loop."
    embedder = HashedEmbeddingProvider()
    database = Database(get_settings())
    try:
        async with database.session_factory() as session:
            document = Document(
                id=uuid4(),
                title="Generic safety",
                source_path="sample_data/manuals/generic-safety.md",
                doc_type="safety",
                equipment_codes=[],
                ingested_at=datetime.now(UTC),
            )
            session.add(document)
            await session.flush()
            session.add(
                DocumentChunk(
                    document_id=document.id,
                    chunk_index=0,
                    content=content,
                    source_path=document.source_path,
                    chunk_metadata={
                        "title": document.title,
                        "equipment_codes": [],
                        "doc_type": "safety",
                    },
                    embedding=embedder.embed_documents([content])[0],
                )
            )
            await session.flush()
            searcher = PgVectorSearcher(session, embedder)
            scoped = await searcher.search(content, equipment_id=CNC_CODE, limit=20)
            unscoped = await searcher.search(content, limit=20)
            await session.rollback()
    finally:
        await database.dispose()
    assert all("generic-safety.md" not in hit.source_path for hit in scoped)
    assert unscoped[0].source_path == "sample_data/manuals/generic-safety.md"
    assert unscoped[0].score == pytest.approx(1.0, abs=SCORE_TOLERANCE)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pgvector_backed_investigations_cite_only_their_equipment(
    require_postgres: None, seeded_plant: PlantSnapshot
) -> None:
    del seeded_plant
    database = Database(get_settings())
    try:
        searcher = SessionFactorySearcher(database.session_factory)
        citations: dict[str, list[str]] = {}
        for request, code in (
            ("Investigate overheating on CNC-042", CNC_CODE),
            ("Investigate PUMP-AX200", PUMP_CODE),
        ):
            reader = InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))
            gate = ApprovalGate()
            runner = InvestigationRunner(
                tools=build_tool_gateway(reader, documents=searcher, authorizer=gate),
                llm=MockLLMProvider(),
                as_of=DEMO_CLOCK,
                approval_gate=gate,
            )
            result = await runner.run(request)
            citations[code] = [
                item.statement
                for item in result.report.findings
                if item.source == "search_documentation"
            ]
    finally:
        await database.dispose()
    assert citations[CNC_CODE]
    assert all("cnc-042-cooling.md" in item for item in citations[CNC_CODE])
    assert citations[PUMP_CODE]
    assert all("pump-ax200-seals.md" in item for item in citations[PUMP_CODE])


@pytest.mark.integration
def test_seeded_investigation_cites_manual(client: TestClient, seeded_plant: PlantSnapshot) -> None:
    del seeded_plant
    response = client.post(
        "/api/v1/investigations",
        json={"request": "Investigate overheating on CNC-042"},
    )
    assert response.status_code == 200
    body = response.json()
    findings = " ".join(item["statement"] for item in body["report"]["findings"])
    assert "cnc-042-cooling.md" in findings
    assert "pump-ax200-seals.md" not in findings
    assert "conveyor-b17-belt.md" not in findings
    assert body["status"] == "awaiting_approval"
