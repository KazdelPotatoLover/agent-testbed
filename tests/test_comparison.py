import csv
import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from agent_testbed.cli import app
from agent_testbed.io import read_json

SMOKE = Path(__file__).resolve().parents[1] / "experiments/smoke-benchmark.yaml"


@pytest.fixture
def reports(tmp_path):
    cli = CliRunner()
    arenas = []
    cfg = yaml.safe_load(SMOKE.read_text())
    for field in ("suite", "grading"):
        cfg[field] = str((SMOKE.parent / cfg[field]).resolve())
    for deadline in (20, 21):
        cfg["execution"]["wall_time_seconds"] = deadline
        cfg["repeats"] = deadline - 19
        path = tmp_path / f"run-{deadline}.yaml"
        path.write_text(yaml.safe_dump(cfg))
        run = cli.invoke(app, ["run", str(path), "--output", str(tmp_path)])
        assert run.exit_code == 0, run.output
        arenas.append(Path(json.loads(run.output)["report"]).with_suffix(".json"))
    return arenas


def test_pair_reports_export_scores_and_explicit_missing_metrics(reports, tmp_path):
    left, _ = reports
    run = CliRunner().invoke(
        app,
        [
            "compare",
            str(left),
            "--left-system",
            "bb",
            "--right-system",
            "crewai",
            "--output",
            str(tmp_path),
        ],
    )
    assert run.exit_code == 0, run.output
    artifact = Path(json.loads(run.output)["comparison"])
    summary = read_json(artifact / "summary.json")
    assert summary["pair_counts"] == {"paired": 1}
    assert summary["scenarios"]["recovery"]["pair_counts"] == {"paired": 1}
    assert summary["metrics"]["last_artifact_passed"]["equal"] == 1
    assert summary["metrics"]["model_requests"]["pairs_measured"] == 0
    assert summary["left"]["model_usage_coverage"] == {"observed": 0, "complete": 0}
    with (artifact / "pairs.csv").open() as stream:
        [row] = list(csv.DictReader(stream))
    assert row["left_native_completed"] == ""
    assert row["delta_last_artifact_passed"] == "0"
    assert (artifact / summary["pairs"][0]["left"]["evidence"]["result"]).is_file()


def test_incompatible_budgets_and_changed_source_reports_are_visible(reports, tmp_path):
    left, right = reports
    args = [
        "compare",
        str(left),
        str(right),
        "--left-system",
        "bb",
        "--right-system",
        "bb",
        "--output",
        str(tmp_path),
    ]
    cli = CliRunner()
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    report = Path(json.loads(result.output)["report"]).with_suffix(".json")
    summary = read_json(report)
    assert summary["pair_counts"] == {"incompatible": 1, "unpaired": 1}
    assert summary["pairs"][0]["incompatible_fields"] == ["wall_time_seconds"]
    assert summary["metrics"]["execution_seconds"]["pairs_measured"] == 0
    right.write_bytes(right.read_bytes() + b" ")
    rejected = cli.invoke(app, args)
    assert rejected.exit_code == 2 and "Comparison summary has changed" in rejected.output
