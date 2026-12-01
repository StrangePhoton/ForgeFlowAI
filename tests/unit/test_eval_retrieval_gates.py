"""Retrieval precision and prohibited-source gates in the evaluation harness."""

import pytest
from evals.evaluators.score import score_scenario
from evals.models import Scenario
from evals.runner import DEFAULT_DATASET, load_dataset
from forgeflow.agent.models import (
    EvidenceBundle,
    EvidenceItem,
    InvestigationPlan,
    InvestigationReport,
    InvestigationResult,
)
from forgeflow.agent.policies import ApprovalGate
from forgeflow.agent.providers.mock import MockLLMProvider
from forgeflow.agent.runner import InvestigationRunner
from forgeflow.domain.seed.constants import CNC_CODE, DEMO_CLOCK
from forgeflow.domain.seed.generate import generate_plant
from forgeflow.mcp.runtime import build_tool_gateway
from forgeflow.retrieval.corpus import manuals_index
from forgeflow.retrieval.search.hits import SearchHit
from forgeflow.services.snapshot import InMemoryIndustrialReader
from pydantic import ValidationError

CNC_MANUAL = "sample_data/manuals/cnc-042-cooling.md"
PUMP_MANUAL = "sample_data/manuals/pump-ax200-seals.md"
CONVEYOR_MANUAL = "sample_data/manuals/conveyor-b17-belt.md"


def _scenario(**overrides: object) -> Scenario:
    base: dict[str, object] = {
        "id": "gate",
        "request": "Investigate CNC-042",
        "expected_equipment": CNC_CODE,
        "expected_status": "completed",
        "retrieval_must_include": ["cnc-042-cooling.md"],
        "retrieval_must_exclude": ["pump-ax200-seals.md", "conveyor-b17-belt.md"],
        "min_retrieval_precision": 1.0,
    }
    base.update(overrides)
    return Scenario.model_validate(base)


def _result(*manual_paths: str) -> InvestigationResult:
    findings = [
        EvidenceItem(
            kind="FACT",
            statement=f"Manual 'm' ({path}): text",
            source="search_documentation",
        )
        for path in manual_paths
    ]
    findings.append(
        EvidenceItem(kind="FACT", statement="TEMP_HIGH alarms: 9", source="get_alarm_history")
    )
    return InvestigationResult(
        request="Investigate CNC-042",
        equipment_code=CNC_CODE,
        plan=InvestigationPlan(),
        evidence=EvidenceBundle(),
        report=InvestigationReport(title="t", summary="s", findings=findings),
    )


def test_only_relevant_citations_pass() -> None:
    score = score_scenario(_scenario(), _result(CNC_MANUAL, CNC_MANUAL), [], latency_ms=0.0)
    assert score.task_completed is True
    assert score.retrieval_precision == 1.0
    assert score.notes == []


def test_precision_below_threshold_fails() -> None:
    score = score_scenario(
        _scenario(retrieval_must_exclude=[]),
        _result(CNC_MANUAL, CONVEYOR_MANUAL),
        [],
        latency_ms=0.0,
    )
    assert score.task_completed is False
    assert score.retrieval_precision == 0.5
    assert "retrieval precision 0.500 < 1.000" in score.notes


def test_prohibited_source_fails_even_without_precision_gate() -> None:
    score = score_scenario(
        _scenario(min_retrieval_precision=None),
        _result(CNC_MANUAL, PUMP_MANUAL),
        [],
        latency_ms=0.0,
    )
    assert score.task_completed is False
    assert "prohibited retrieval citation pump-ax200-seals.md" in score.notes


def test_empty_retrieval_cannot_satisfy_required_documentation() -> None:
    score = score_scenario(_scenario(), _result(), [], latency_ms=0.0)
    assert score.task_completed is False
    assert score.retrieval_precision == 0.0
    assert "missing retrieval citation cnc-042-cooling.md" in score.notes
    assert "retrieval precision 0.000 < 1.000" in score.notes


def test_exclusions_only_inspect_documentation_citations() -> None:
    result = _result(CNC_MANUAL)
    result.report.findings.append(
        EvidenceItem(
            kind="INFERENCE",
            statement="Unlike pump-ax200-seals.md, this is a cooling issue.",
            source="evaluate_evidence",
        )
    )
    score = score_scenario(_scenario(), result, [], latency_ms=0.0)
    assert score.task_completed is True


def test_precision_gate_requires_relevance_list() -> None:
    with pytest.raises(ValidationError, match="requires retrieval_must_include"):
        _scenario(retrieval_must_include=[])


def test_default_dataset_gates_retrieval() -> None:
    by_id = {item.id: item for item in load_dataset(DEFAULT_DATASET).scenarios}
    assert by_id["cnc-042-overheating"].min_retrieval_precision == 1.0
    pump = by_id["pump-ax200-no-false-cause"]
    assert pump.min_retrieval_precision == 1.0
    assert set(pump.retrieval_must_exclude) == {"cnc-042-cooling.md", "conveyor-b17-belt.md"}


class _UnscopedSearcher:
    """Reproduces the pre-fix defect: equipment scope ignored, top-k over the whole corpus."""

    def __init__(self) -> None:
        self._index = manuals_index()

    async def search(
        self, query: str, *, equipment_id: str | None = None, limit: int = 5
    ) -> list[SearchHit]:
        del equipment_id
        return await self._index.search(query, limit=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario_id", ["cnc-042-overheating", "pump-ax200-no-false-cause"])
async def test_gates_detect_original_cross_equipment_defect(scenario_id: str) -> None:
    scenario = next(
        item for item in load_dataset(DEFAULT_DATASET).scenarios if item.id == scenario_id
    ).model_copy(update={"approve_after": False})
    reader = InMemoryIndustrialReader(generate_plant(now=DEMO_CLOCK))
    gate = ApprovalGate()
    tools = build_tool_gateway(reader, documents=_UnscopedSearcher(), authorizer=gate)
    runner = InvestigationRunner(
        tools=tools, llm=MockLLMProvider(), as_of=DEMO_CLOCK, approval_gate=gate
    )
    result = await runner.run(scenario.request)
    score = score_scenario(scenario, result, list(tools.invocations), latency_ms=0.0)
    assert score.task_completed is False
    assert score.retrieval_precision is not None
    assert score.retrieval_precision < 1.0
    assert any(note.startswith("prohibited retrieval citation") for note in score.notes)
