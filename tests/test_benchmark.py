import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from agent_testbed import bb_benchmark
from agent_testbed.benchmark_tasks import fixture_delivery
from agent_testbed.cli import app
from agent_testbed.contracts import WorkerRequest
from agent_testbed.task_tools import TaskTools

ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "experiments/smoke-benchmark.yaml"


def test_first_qualified_submission_survives_a_later_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def submit_three(request: WorkerRequest, tools: TaskTools) -> None:
        correct = fixture_delivery(request, tools)
        tools.submit_artifacts({"totals.csv": "order,total\nA,0\n"})
        tools.submit_artifacts(correct)
        tools.submit_artifacts({"totals.csv": "order,total\nA,99\n"})

    monkeypatch.setattr(bb_benchmark, "execute_fixture", submit_three)
    run = CliRunner().invoke(app, ["run", str(SMOKE), "--output", str(tmp_path)])
    assert run.exit_code == 0, run.output
    index = json.loads(run.output)
    row = json.loads(Path(index["report"]).with_suffix(".json").read_text())["rows"][0]
    assert row["score_status"] == "failed"
    assert row["artifact_passed"] is True
    assert row["first_qualified_submission_seconds"] >= 0
    assert [sample["status"] for sample in row["submissions"]] == ["failed", "passed", "failed"]
    assert row["first_qualified_submission"] == row["submissions"][1]["sequence"]
    frozen = Path(index["experiment"]) / row["submissions"][1]["snapshot"]
    assert (frozen.parent / "artifacts" / "totals.csv").read_text() != "order,total\nA,99\n"


def test_recovery_task_runs_on_both_execution_paths(tmp_path: Path) -> None:
    run = CliRunner().invoke(
        app,
        ["run", str(SMOKE), "--output", str(tmp_path)],
    )
    assert run.exit_code == 0, run.output
    report = Path(json.loads(run.output)["report"])
    result = json.loads(report.with_suffix(".json").read_text())
    assert result["mode"] == "offline-benchmark"
    assert [row["system_id"] for row in result["rows"]] == ["bb", "crewai"]
    assert [row["verdict"] for row in result["rows"]] == ["passed", "passed"]
    for row in result["rows"]:
        evidence = Path(json.loads(run.output)["experiment"]) / row["tool_events"]
        events = json.loads(evidence.read_text())
        assert [event["result"] for event in events if event["target"] == "orders-b.csv"] == [
            "temporarily unavailable",
            "read",
        ]
        assert row["cleanup_status"] == "confirmed"


@pytest.mark.parametrize(
    ("probe", "score"),
    [("TESTBED_BB_FIXTURE_HOLD", "passed"), ("TESTBED_BB_FIXTURE_LATE_SUBMIT", "failed")],
)
def test_timeout_overrides_correct_artifact_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: str, score: str
) -> None:
    config = yaml.safe_load(SMOKE.read_text())
    for field in ("suite", "grading"):
        config[field] = str((SMOKE.parent / config[field]).resolve())
    config["execution"]["wall_time_seconds"] = 1
    path = tmp_path / "short.yaml"
    path.write_text(yaml.safe_dump(config))
    monkeypatch.setenv(probe, "1")

    run = CliRunner().invoke(app, ["run", str(path), "--output", str(tmp_path)])
    assert run.exit_code == 0, run.output
    experiment = json.loads(run.output)
    summary = Path(experiment["report"]).with_suffix(".json")
    bb = json.loads(summary.read_text())["rows"][0]
    assert (bb["execution_status"], bb["score_status"], bb["verdict"]) == (
        "timed_out",
        score,
        "failed",
    )
    events = json.loads((Path(experiment["experiment"]) / bb["tool_events"]).read_text())
    expected = "deadline" if probe.endswith("LATE_SUBMIT") else "accepted"
    assert any(e["operation"] == "submit_artifacts" and e["result"] == expected for e in events)


def test_resume_reuses_remote_board_after_confirmation_response_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = CliRunner()
    monkeypatch.setenv("TESTBED_BB_FIXTURE_LOSE_CONFIRM", "1")
    first = cli.invoke(app, ["run", str(SMOKE), "--output", str(tmp_path)])
    assert first.exit_code == 0, first.output
    experiment = json.loads(first.output)["experiment"]
    status = cli.invoke(app, ["status", experiment])
    pending = json.loads(status.output)
    assert pending["state"] == "recovery_required"
    initial_attempt = pending["runs"][0]["current_attempt_id"]

    monkeypatch.delenv("TESTBED_BB_FIXTURE_LOSE_CONFIRM")
    resumed = cli.invoke(app, ["resume", experiment])
    assert resumed.exit_code == 0, resumed.output
    final = json.loads(cli.invoke(app, ["status", experiment]).output)
    assert final["state"] == "execution_complete"
    assert final["runs"][0]["current_attempt_id"] == initial_attempt
    summary = Path(json.loads(resumed.output)["report"]).with_suffix(".json")
    bb = json.loads(summary.read_text())["rows"][0]
    assert bb["verdict"] == "passed"
    events = json.loads((Path(experiment) / bb["tool_events"]).read_text())
    assert sum(event["result"] == "accepted" for event in events) == 1


def test_six_task_matrix_is_paired_and_reported_by_scenario(tmp_path: Path) -> None:
    cli = CliRunner()
    config = str(ROOT / "experiments/benchmark-offline.yaml")
    planned = cli.invoke(app, ["dry-run", config])
    assert planned.exit_code == 0, planned.output
    runs = json.loads(planned.output)["runs"]
    assert len(runs) == len({run["run_id"] for run in runs}) == 36
    for index in range(0, len(runs), 2):
        first, second = runs[index : index + 2]
        assert (first["task_id"], first["repeat_index"]) == (
            second["task_id"],
            second["repeat_index"],
        )
        assert first["system_id"] == ("bb" if index % 4 == 0 else "crewai")
        assert second["system_id"] != first["system_id"]

    executed = cli.invoke(app, ["run", config, "--output", str(tmp_path)])
    assert executed.exit_code == 0, executed.output
    summary = Path(json.loads(executed.output)["report"]).with_suffix(".json")
    report = json.loads(summary.read_text())
    assert report["planned_runs"] == report["recorded_runs"] == 36
    assert set(report["scenarios"]) == {"parallel", "handoff", "recovery"}
    for systems in report["scenarios"].values():
        assert set(systems) == {"bb", "crewai"}
        assert all(stats["valid_runs"] == stats["passed"] == 6 for stats in systems.values())
