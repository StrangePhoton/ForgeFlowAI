"""Investigation-aware documentation queries and scoped citations through the graph."""

import pytest
from forgeflow.agent.documentation_query import MAX_QUERY_CHARS, build_documentation_query
from forgeflow.agent.policies import ApprovalGate
from forgeflow.agent.providers.mock import MockLLMProvider
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.domain.seed.constants import CNC_CODE, DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.retrieval.corpus import manuals_index
from forgeflow.retrieval.search.hits import SearchHit
from forgeflow.services.snapshot import InMemoryIndustrialReader

PUMP_CODE = "PUMP-AX200"
CNC_EQUIPMENT = {
    "code": CNC_CODE,
    "name": "Finish mill cell 4",
    "equipment_type": "cnc",
    "model": "FX-400",
    "manufacturer": "ForgeMach",
}


class _RecordingSearcher:
    def __init__(self) -> None:
        self._index = manuals_index()
        self.calls: list[tuple[str, str | None]] = []

    async def search(
        self, query: str, *, equipment_id: str | None = None, limit: int = 5
    ) -> list[SearchHit]:
        self.calls.append((query, equipment_id))
        return await self._index.search(query, equipment_id=equipment_id, limit=limit)


def _runner(searcher: _RecordingSearcher) -> InvestigationRunner:
    reader = InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))
    gate = ApprovalGate()
    return InvestigationRunner(
        tools=build_tool_gateway(reader, documents=searcher, authorizer=gate),
        llm=MockLLMProvider(),
        as_of=DEMO_CLOCK,
        approval_gate=gate,
    )


def test_query_uses_equipment_alarms_maintenance_and_request() -> None:
    query = build_documentation_query(
        equipment_code=CNC_CODE,
        equipment=CNC_EQUIPMENT,
        alarms=[{"code": "TEMP_HIGH"}, {"code": "TEMP_HIGH"}],
        maintenance=[{"title": "Cooling system inspection"}],
        request="Investigate overheating on CNC-042",
    )
    assert query == (
        "CNC-042 Finish mill cell 4 cnc FX-400 ForgeMach TEMP_HIGH "
        "Cooling system inspection Investigate overheating on CNC-042"
    )


def test_query_is_deterministic_and_order_independent() -> None:
    first = build_documentation_query(
        equipment_code=PUMP_CODE,
        equipment=None,
        alarms=[{"code": "VIB_HIGH"}, {"code": "SEAL_LEAK"}],
        maintenance=[{"title": "b"}, {"title": "a"}],
        request="  Investigate \n PUMP-AX200 ",
    )
    second = build_documentation_query(
        equipment_code=PUMP_CODE,
        equipment=None,
        alarms=[{"code": "SEAL_LEAK"}, {"code": "VIB_HIGH"}],
        maintenance=[{"title": "a"}, {"title": "b"}],
        request="Investigate PUMP-AX200",
    )
    assert first == second == "PUMP-AX200 SEAL_LEAK VIB_HIGH a b Investigate PUMP-AX200"


def test_query_ignores_non_string_fields_and_is_bounded() -> None:
    query = build_documentation_query(
        equipment_code=CNC_CODE,
        equipment={"name": None, "model": 7, "manufacturer": "  "},
        alarms=[{"code": None}, {}],
        maintenance=[{"title": "x" * 5000}],
        request="y" * 5000,
    )
    assert query.startswith(f"{CNC_CODE} xxx")
    assert len(query) <= MAX_QUERY_CHARS


@pytest.mark.asyncio
async def test_pump_investigation_is_not_searched_with_cooling_terms() -> None:
    searcher = _RecordingSearcher()
    result = await _runner(searcher).run("Investigate PUMP-AX200")
    assert len(searcher.calls) == 1
    query, equipment_id = searcher.calls[0]
    assert equipment_id == PUMP_CODE
    assert "cool" not in query.lower()
    assert "AX-200" in query
    assert "VIB_HIGH" in query
    citations = [
        item.statement for item in result.report.findings if item.source == "search_documentation"
    ]
    assert citations
    assert all("pump-ax200-seals.md" in statement for statement in citations)


@pytest.mark.asyncio
async def test_cnc_investigation_cites_only_cnc_manual() -> None:
    searcher = _RecordingSearcher()
    result = await _runner(searcher).run("Investigate overheating on CNC-042")
    query, equipment_id = searcher.calls[0]
    assert equipment_id == CNC_CODE
    assert "TEMP_HIGH" in query
    assert "FX-400" in query
    citations = [
        item.statement for item in result.report.findings if item.source == "search_documentation"
    ]
    assert len(citations) == 2
    assert all("cnc-042-cooling.md" in statement for statement in citations)
    assert result.status == "awaiting_approval"
    assert result.report.evidence_sufficient is True


@pytest.mark.asyncio
async def test_unresolved_equipment_skips_documentation_search() -> None:
    searcher = _RecordingSearcher()
    result = await _runner(searcher).run("Investigate vibration on PRESS-NOPE-99")
    assert searcher.calls == []
    assert not [item for item in result.report.findings if item.source == "search_documentation"]
