"""Exit-code contract of ``python -m evals``: reports are written, then failures exit 1."""

import json
import os
import subprocess
import sys
from pathlib import Path

from evals.models import Dataset, EvalReport, Scenario
from evals.runner import DEFAULT_DATASET, load_dataset, main

REPO_ROOT = Path(__file__).resolve().parents[2]
CNC_SCENARIO = "cnc-042-overheating"
PUMP_SCENARIO = "pump-ax200-no-false-cause"
CNC_ONLY_SECOND_CHUNK = "Stop the spindle"
"""Text that appears in only one of the two CNC-042 manual citations."""


def _scenario(scenario_id: str, **overrides: object) -> Scenario:
    base = next(item for item in load_dataset(DEFAULT_DATASET).scenarios if item.id == scenario_id)
    return Scenario.model_validate({**base.model_dump(), **overrides})


def _write_dataset(tmp_path: Path, *scenarios: Scenario) -> Path:
    path = tmp_path / "dataset.json"
    path.write_text(Dataset(version=1, scenarios=list(scenarios)).model_dump_json(), "utf-8")
    return path


def _report(output_dir: Path) -> EvalReport:
    return EvalReport.model_validate_json((output_dir / "latest.json").read_text("utf-8"))


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "LLM_PROVIDER": "mock", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-m", "evals", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_default_suite_passes_with_exit_code_zero(tmp_path: Path) -> None:
    assert main(["--output-dir", str(tmp_path)]) == 0
    report = _report(tmp_path)
    assert report.scenario_count == 7
    assert all(item.task_completed for item in report.scenarios)
    assert (tmp_path / "latest.md").is_file()


def test_unmet_acceptance_criterion_exits_one_and_keeps_reports(tmp_path: Path) -> None:
    dataset = _write_dataset(
        tmp_path,
        _scenario(PUMP_SCENARIO),
        _scenario(CNC_SCENARIO, expected_status="completed", approve_after=False),
    )
    output = tmp_path / "reports"
    assert main(["--dataset", str(dataset), "--output-dir", str(output)]) == 1
    report = _report(output)
    by_id = {item.id: item for item in report.scenarios}
    assert by_id[PUMP_SCENARIO].task_completed is True
    assert by_id[CNC_SCENARIO].task_completed is False
    assert "status awaiting_approval != completed" in by_id[CNC_SCENARIO].notes
    assert CNC_SCENARIO in (output / "latest.md").read_text("utf-8")


def test_failed_retrieval_precision_exits_one(tmp_path: Path) -> None:
    dataset = _write_dataset(
        tmp_path,
        _scenario(
            CNC_SCENARIO,
            retrieval_must_include=[CNC_ONLY_SECOND_CHUNK],
            retrieval_must_exclude=[],
            min_retrieval_precision=1.0,
            approve_after=False,
            expected_status_after_approve=None,
            expect_work_order_after_approve=None,
        ),
    )
    output = tmp_path / "reports"
    assert main(["--dataset", str(dataset), "--output-dir", str(output)]) == 1
    (score,) = _report(output).scenarios
    assert score.retrieval_precision == 0.5
    assert score.notes == ["retrieval precision 0.500 < 1.000"]


def test_cli_process_exits_zero_when_all_scenarios_pass(tmp_path: Path) -> None:
    dataset = _write_dataset(tmp_path, _scenario(PUMP_SCENARIO))
    output = tmp_path / "reports"
    completed = _run_cli("--dataset", str(dataset), "--output-dir", str(output))
    assert completed.returncode == 0, completed.stderr
    assert "failed scenarios" not in completed.stderr
    assert _report(output).scenarios[0].task_completed is True


def test_cli_process_exits_one_on_prohibited_citation_and_writes_reports(tmp_path: Path) -> None:
    dataset = _write_dataset(
        tmp_path,
        _scenario(
            CNC_SCENARIO,
            retrieval_must_exclude=["cnc-042-cooling.md"],
            approve_after=False,
            expected_status_after_approve=None,
            expect_work_order_after_approve=None,
        ),
    )
    output = tmp_path / "reports"
    completed = _run_cli("--dataset", str(dataset), "--output-dir", str(output))
    assert completed.returncode == 1
    assert f"failed scenarios: {CNC_SCENARIO}" in completed.stderr
    (score,) = _report(output).scenarios
    assert score.notes == ["prohibited retrieval citation cnc-042-cooling.md"]
    payload = json.loads((output / "latest.json").read_text("utf-8"))
    assert payload["scenarios"][0]["task_completed"] is False
    assert "prohibited retrieval citation" in (output / "latest.md").read_text("utf-8")


def test_cli_process_does_not_mask_runtime_errors(tmp_path: Path) -> None:
    completed = _run_cli(
        "--dataset", str(tmp_path / "missing.json"), "--output-dir", str(tmp_path / "out")
    )
    assert completed.returncode != 0
    assert "Traceback" in completed.stderr
    assert "FileNotFoundError" in completed.stderr
    assert not (tmp_path / "out").exists()
