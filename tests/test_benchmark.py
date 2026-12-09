import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from agent_testbed.cli import app

ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "experiments/smoke-benchmark.yaml"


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
