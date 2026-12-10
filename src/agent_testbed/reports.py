"""Versioned, evidence-linked JSON/Markdown reports with explicit missing values."""

import os
from collections import Counter
from pathlib import Path
from typing import Any

from agent_testbed.contracts import RunResult, ScoreResult
from agent_testbed.io import (
    TestbedError,
    contained_path,
    digest,
    ensure_json,
    identifier,
    now,
    read_json,
    sha256_file,
    write_json_new,
    write_new,
)


def _md(value: str) -> str:
    return value.replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;").replace("\n", " ")


def _seconds(value: float | None) -> str:
    return f"{value:.2f}" if value is not None else "—"


def _verdict(execution: str, score: str) -> str:
    if execution == "cancelled":
        return "incomplete"
    if execution in {"agent_error", "timed_out"}:
        return "failed"
    if execution == "infra_error" or score == "grader_error":
        return "invalid"
    return score


def _outcome_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(row["verdict"] for row in rows)
    valid = counts["passed"] + counts["failed"]
    artifacts = [row["artifact_passed"] for row in rows if row.get("artifact_passed") is not None]
    return {
        "planned_runs": len(rows),
        "passed": counts["passed"],
        "failed": counts["failed"],
        "invalid": counts["invalid"],
        "incomplete": counts["incomplete"],
        "unscored": counts["unscored"],
        "valid_runs": valid,
        "pass_rate": counts["passed"] / valid if valid else None,
        "artifact_passed": sum(artifacts),
        "artifact_scored": len(artifacts),
        "artifact_pass_rate": sum(artifacts) / len(artifacts) if artifacts else None,
        "failure_reasons": dict(
            Counter(row["failure_reason"] for row in rows if row.get("failure_reason"))
        ),
        "observed_tokens": sum(
            row["model_tokens"] for row in rows if row.get("model_tokens") is not None
        )
        if any(row.get("model_tokens") is not None for row in rows)
        else None,
        "runs_reporting_tokens": sum(row.get("model_tokens") is not None for row in rows),
    }


def _failure_reason(result: RunResult, score: ScoreResult | None) -> str | None:
    if result.execution_status != "finished":
        return result.execution_status
    if score and score.status == "grader_error":
        return "grader_error"
    if score and score.status == "failed":
        if any(rule.explanation == "Required output is missing" for rule in score.rules):
            return "missing_artifact"
        return "incorrect_artifact"
    return None


def _submission_metrics(result: RunResult, score: ScoreResult | None) -> dict[str, Any]:
    history = result.submission_history
    grades = score.submission_scores if score else None
    first = None
    artifact_passed = None
    if grades is not None and history:
        first = next((item for item in grades if item.status == "passed"), None)
        if first or (not history.complete and score and score.status == "passed"):
            artifact_passed = True
        elif history.complete and all(item.status != "grader_error" for item in grades):
            artifact_passed = False
        if not history.complete or (
            first
            and any(
                item.status == "grader_error"
                and item.submission.sequence < first.submission.sequence
                for item in grades
            )
        ):
            first = None
    elif score and history is None and score.status != "grader_error":
        artifact_passed = score.status == "passed"
    started = result.execution_started_at_epoch
    return {
        "artifact_passed": artifact_passed,
        "submission_history_complete": history.complete if history else None,
        "submissions": [
            {
                **item.submission.model_dump(),
                "snapshot_id": item.snapshot_id,
                "status": item.status,
            }
            for item in grades or []
        ],
        "first_qualified_submission": first.submission.sequence if first else None,
        "first_qualified_submission_seconds": (
            max(0.0, first.submission.received_at_epoch - started)
            if first and started is not None
            else None
        ),
    }


def report_experiment(root: Path, score_batch: Path | None = None) -> Path:
    root = root.resolve()
    manifest = read_json(root / "experiment.json")
    if score_batch is None:
        batches = list((root / "scores").glob("*/manifest.json"))
        if batches:
            score_batch = max(batches, key=lambda p: read_json(p)["created_at"])
    scores = {}
    if score_batch is not None:
        score_batch = score_batch.resolve()
        if not score_batch.is_relative_to(root):
            raise TestbedError("Score batch must belong to this experiment")
        batch = read_json(score_batch)
        if batch["experiment_id"] != manifest["experiment_id"]:
            raise TestbedError("Score batch identity mismatch")
        for entry in batch["scores"]:
            path = contained_path(root, entry["path"])
            if sha256_file(path) != entry["sha256"]:
                raise TestbedError("Score record has changed")
            loaded_score = ScoreResult.model_validate(read_json(path))
            if loaded_score.run_id in scores:
                raise TestbedError("Score batch contains duplicate run IDs")
            scores[loaded_score.run_id] = (loaded_score, path)
    rows = []
    task_scenarios = {task["task_id"]: task.get("scenario") for task in manifest["tasks"]}
    evaluation_mode = manifest.get("evaluation_mode", "mock")
    for entry in manifest["results"]:
        path = contained_path(root, entry["path"])
        if sha256_file(path) != entry["sha256"]:
            raise TestbedError("Run result has changed")
        result = RunResult.model_validate(read_json(path))
        for file, expected_hash in result.evidence_hashes.items():
            if sha256_file(contained_path(path.parent, file)) != expected_hash:
                raise TestbedError("Run evidence has changed")
        score_and_path = scores.get(result.run.run_id)
        score = score_and_path[0] if score_and_path else None
        score_status = score.status if score else "unscored"
        submissions = _submission_metrics(result, score)
        usage = result.usage
        tokens = (
            usage.input_tokens + usage.output_tokens
            if usage and usage.input_tokens is not None and usage.output_tokens is not None
            else None
        )
        rows.append(
            {
                "run_id": result.run.run_id,
                "task_id": result.run.task_id,
                "system_id": result.run.system_id,
                "scenario": task_scenarios[result.run.task_id],
                "repeat_index": result.run.repeat_index,
                "execution_status": result.execution_status,
                "cleanup_status": result.cleanup_status,
                "cleanup_seconds": result.cleanup_seconds,
                "self_reported_success": result.self_reported_success,
                "score_status": score_status,
                "verdict": _verdict(result.execution_status, score_status),
                "failure_reason": _failure_reason(result, score),
                "error": result.error or (score.error if score else None),
                "score_id": score.score_id if score else None,
                "elapsed_seconds": result.elapsed_seconds,
                "model_tokens": tokens,
                "real_model_requests": usage.real_model_requests if usage else None,
                "observed_model_requests": usage.observed_model_requests if usage else None,
                "model_cost": usage.model_cost if usage else None,
                "usage_source": usage.source if usage else None,
                "usage_complete": usage.complete if usage else False,
                "usage_missing_reason": None if tokens is not None else "model usage unavailable",
                "result": entry["path"],
                "snapshot": result.snapshot,
                "inspect_log": result.inspect_log,
                "tool_events": result.tool_events,
                "framework_log": result.framework_log,
                "score": str(score_and_path[1].relative_to(root)) if score_and_path else None,
                **submissions,
            }
        )
    recorded_ids = {row["run_id"] for row in rows}
    runs_by_id = {run["run_id"]: run for run in manifest.get("plan", [])}
    unrecorded = []
    for state in manifest.get("run_states", []):
        if state["run_id"] in recorded_ids:
            continue
        run = runs_by_id.get(state["run_id"], {})
        unrecorded.append(
            {
                **run,
                **state,
                "scenario": task_scenarios.get(run.get("task_id")),
                "verdict": "incomplete",
                "failure_reason": state["terminal_reason"] or state["phase"],
            }
        )
    planned = rows + unrecorded
    summary: dict[str, Any] = {
        "schema_version": "1",
        "experiment_id": manifest["experiment_id"],
        "created_at": now(),
        "config_hash": manifest.get("config_hash"),
        "mode": (
            "deterministic_mock_only_not_agent_capability_evidence"
            if evaluation_mode == "mock"
            else evaluation_mode
        ),
        "planned_runs": manifest["planned_runs"],
        "recorded_runs": len(rows),
        "unrecorded_runs": unrecorded,
        "run_states": manifest.get("run_states", []),
        "score_counts": dict(Counter(row["score_status"] for row in rows)),
        "systems": {},
        "scenarios": {},
        "rows": rows,
    }
    for system in manifest["systems"]:
        group = [row for row in rows if row["system_id"] == system]
        outcomes = _outcome_counts([row for row in planned if row.get("system_id") == system])
        model_cost = (
            sum(row["model_cost"] for row in group)
            if group
            and all(row["usage_complete"] and row["model_cost"] is not None for row in group)
            else None
        )
        summary["systems"][system] = {
            "recorded_runs": len(group),
            **outcomes,
            "grader_error": sum(row["score_status"] == "grader_error" for row in group),
            "model_tokens": (
                sum(row["model_tokens"] for row in group)
                if group
                and all(row["usage_complete"] and row["model_tokens"] is not None for row in group)
                else None
            ),
            "model_cost": model_cost,
            "model_cost_per_success": (
                model_cost / outcomes["passed"]
                if model_cost is not None and outcomes["passed"]
                else None
            ),
        }
    for scenario in sorted(set(task_scenarios.values()) - {None}):
        summary["scenarios"][scenario] = {
            system: _outcome_counts(
                [
                    row
                    for row in planned
                    if row.get("system_id") == system and row["scenario"] == scenario
                ]
            )
            for system in manifest["systems"]
        }
    report = root / "reports" / identifier("report")
    # Pin the exact execution index: subsequent resume must not alter old report evidence.
    evidence_manifest = root / "manifests" / f"{digest(manifest)}.json"
    ensure_json(evidence_manifest, manifest)
    write_json_new(report / "summary.json", summary)
    write_json_new(
        report / "manifest.json",
        {
            "experiment_sha256": sha256_file(evidence_manifest),
            "experiment_manifest": str(evidence_manifest.relative_to(root)),
            "score_batch": str(score_batch.relative_to(root)) if score_batch else None,
            "score_batch_sha256": sha256_file(score_batch) if score_batch else None,
            "score_ids": [row["score_id"] for row in rows],
        },
    )
    lines = [
        "# Agent Testbed — Evaluation report",
        "",
        (
            "> Offline engineering fixtures. These results measure the evaluation pipeline."
            if evaluation_mode != "live-benchmark"
            else "> Live benchmark results."
        ),
        "> Model cost only; host compute and developer time are not priced.",
        "",
        f"Experiment: `{manifest['experiment_id']}`",
        f"Planned: {manifest['planned_runs']} · Recorded: {len(rows)}",
    ]
    inputs = []
    for label, name in (
        ("Resolved configuration", "config.resolved.json"),
        ("Run plan", "plan.json"),
    ):
        source = root / name
        if source.is_file():
            inputs.append(f"[{label}](<{os.path.relpath(source, report)}>)")
    if inputs:
        lines.extend(["", " · ".join(inputs)])
    lines.extend(
        [
            "",
            "| System | Passed | Failed | Unscored | Grader errors | Model tokens |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for system, stats in summary["systems"].items():
        lines.append(
            f"| {_md(system)} | {stats['passed']} | {stats['failed']} | {stats['unscored']} "
            f"| {stats['grader_error']} | {stats['model_tokens']} |"
        )
    if any(row["submission_history_complete"] is not None for row in rows):
        lines.extend(
            [
                "",
                "## Independent artifact grading",
                "",
                "| System | Runs with a qualified artifact |",
                "|---|---:|",
            ]
        )
        for system, stats in summary["systems"].items():
            artifacts = f"{stats['artifact_passed']}/{stats['artifact_scored']}"
            lines.append(f"| {_md(system)} | {artifacts} |")
        lines.extend(
            [
                "",
                "| Task | System | Repeat | First qualified submission (s) |",
                "|---|---|---:|---:|",
            ]
        )
        for row in rows:
            lines.append(
                f"| {_md(row['task_id'])} | {_md(row['system_id'])} | "
                f"{row['repeat_index']} | {_seconds(row['first_qualified_submission_seconds'])} |"
            )
    if summary["scenarios"]:
        lines.extend(
            [
                "",
                "## Scenario results",
                "",
                "| Scenario | System | Passed | Valid | Failed | Invalid | Incomplete | Reasons |",
                "|---|---|---:|---:|---:|---:|---:|---|",
            ]
        )
        for scenario, systems in summary["scenarios"].items():
            for system, stats in systems.items():
                reasons = ", ".join(f"{key} ({n})" for key, n in stats["failure_reasons"].items())
                lines.append(
                    f"| {_md(scenario)} | {_md(system)} | {stats['passed']} "
                    f"| {stats['valid_runs']} | {stats['failed']} | {stats['invalid']} "
                    f"| {stats['incomplete']} | {_md(reasons) or '—'} |"
                )
    lines.extend(
        [
            "",
            "## Per-run evidence",
            "",
            "| Task | Repeat | System | Execution | Result | Seconds | Cleanup seconds | "
            "Model tokens | Evidence |",
            "|---|---:|---|---|---|---:|---:|---:|---|",
        ]
    )
    for row in rows:
        links = []
        for key in ("result", "snapshot", "inspect_log", "framework_log", "tool_events", "score"):
            if row[key]:
                relative = os.path.relpath(root / row[key], report)
                links.append(f"[{key}](<{relative}>)")
        cleanup_value = _seconds(row["cleanup_seconds"])
        lines.append(
            f"| {_md(row['task_id'])} | {row['repeat_index']} | {_md(row['system_id'])} "
            f"| {row['execution_status']} | {row['verdict']} | {row['elapsed_seconds']:.2f} "
            f"| {cleanup_value} "
            f"| {row['model_tokens'] if row['model_tokens'] is not None else 'unknown'} "
            f"| {' · '.join(links)} |"
        )
    if unrecorded:
        lines.extend(
            [
                "",
                "## Scheduled runs without execution artifacts",
                "",
                "These remain unscored; cancellation before dispatch "
                "is not an Agent capability failure.",
                "",
                "| Run | Task | Repeat | System | Phase | Stop reason | Cleanup |",
                "|---|---|---:|---|---|---|---|",
            ]
        )
        for state in unrecorded:
            lines.append(
                f"| {_md(state['run_id'])} | {_md(state.get('task_id', '—'))} "
                f"| {state.get('repeat_index', '—')} | {_md(state.get('system_id', '—'))} "
                f"| {_md(state['phase'])} "
                f"| {_md(str(state['terminal_reason']))} | {_md(state['cleanup_status'])} |"
            )
    lines.extend(["", "Zero successes → cost per success is null, not zero.", ""])
    write_new(report / "summary.md", "\n".join(lines).encode())
    return report
