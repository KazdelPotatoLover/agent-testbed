from pathlib import Path

from agent_testbed.config import load_experiment
from agent_testbed.contracts import RunResult
from agent_testbed.grading import score_experiment
from agent_testbed.io import now, read_json, sha256_file, write_json_new
from agent_testbed.storage import freeze_outputs

ROOT = Path(__file__).resolve().parents[1]


def test_benchmark_wrong_answers_fail_the_public_scoring_entry_point(tmp_path: Path) -> None:
    experiment = load_experiment(ROOT / "experiments/benchmark-offline.yaml")
    results = []
    for loaded_task in experiment.tasks:
        task = loaded_task.spec
        run = next(item for item in experiment.matrix("offline") if item.task_id == task.task_id)
        attempt = tmp_path / run.run_id
        output = attempt / "output"
        output.mkdir(parents=True)
        for rule in experiment.grading.rules:
            if rule.task_id != task.task_id:
                continue
            filename = rule.expected.path.replace(".expected.", ".wrong.")
            wrong = (experiment.grading_root / filename).read_bytes()
            (output / rule.output_path).write_bytes(wrong)
        freeze_outputs(task, output, attempt / "snapshot", run.run_id, "attempt-wrong")
        snapshot = attempt / "snapshot" / "manifest.json"
        path = attempt / "result.json"
        result = RunResult(
            run=run,
            attempt_id="attempt-wrong",
            execution_status="finished",
            self_reported_success=True,
            started_at=now(),
            finished_at=now(),
            elapsed_seconds=0,
            inspect_log=None,
            snapshot=str(snapshot.relative_to(tmp_path)),
            usage=None,
        )
        write_json_new(path, result.model_dump())
        results.append(
            {
                "path": str(path.relative_to(tmp_path)),
                "sha256": sha256_file(path),
                "snapshot_sha256": sha256_file(snapshot),
            }
        )
    write_json_new(
        tmp_path / "experiment.json",
        {
            "experiment_id": "offline",
            "tasks": [task.spec.model_dump() for task in experiment.tasks],
            "results": results,
        },
    )
    batch = score_experiment(tmp_path, experiment.grading_root / "grading.yaml")
    scores = [read_json(tmp_path / entry["path"]) for entry in read_json(batch)["scores"]]
    assert len(scores) == 6
    assert all(score["status"] == "failed" for score in scores)
