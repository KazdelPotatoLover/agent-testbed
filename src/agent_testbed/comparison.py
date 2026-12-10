"""Pair committed report evidence without running systems or graders."""

import csv
import io
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from agent_testbed.contracts import ExperimentConfig, RunResult
from agent_testbed.io import (
    TestbedError,
    contained_path,
    digest,
    identifier,
    read_json,
    sha256_file,
    write_json_new,
    write_new,
)
from agent_testbed.storage import verify_snapshot

Key = tuple[str, str, int]

# Metric name, display label, preference for larger values.
METRICS = (
    ("last_artifact_passed", "Final snapshot passes", True),
    ("qualified_artifact", "Qualified artifact under recorded scope", True),
    ("execution_finished", "Execution finished", True),
    ("native_completed", "Native project completed", True),
    ("first_receipt_seconds", "First submission receipt (s)", False),
    ("first_qualified_seconds", "First qualified submission (s)", False),
    ("first_vote_to_verifier_seconds", "First vote to verifier assignment (s)", False),
    ("acceptance_complete_seconds", "Acceptance complete (s)", False),
    ("native_completion_seconds", "Native completion (s)", False),
    ("execution_seconds", "Execution window (s)", False),
    ("cleanup_seconds", "Cleanup (s)", False),
    ("model_requests", "Gateway model requests", False),
    ("input_tokens", "Gateway input tokens", False),
    ("uncached_input_tokens", "Gateway uncached input tokens", False),
    ("output_tokens", "Gateway output tokens", False),
)


@dataclass(frozen=True)
class Arm:
    summary: Path
    root: Path
    system: str
    experiment: str
    conditions: dict[str, Any]
    runtime: dict[str, Any] | None
    planned: dict[Key, dict[str, Any]]
    rows: dict[str, dict[str, Any]]
    tasks: dict[tuple[str, str], dict[str, Any]]
    results: dict[str, dict[str, Any]]
    scores: dict[str, str]


def _verified(root: Path, metadata: dict[str, Any], name: str, hash_name: str) -> Path:
    path = contained_path(root, metadata[name])
    if sha256_file(path) != metadata.get(hash_name):
        raise TestbedError(f"Comparison evidence has changed: {path}")
    return path


def _load(summary: Path, system: str) -> Arm:
    summary = summary.resolve()
    if (
        len(summary.parents) < 3
        or summary.name != "summary.json"
        or summary.parents[1].name != "reports"
    ):
        raise TestbedError("Select a report's summary.json inside an experiment reports directory")
    root = summary.parents[2]
    manifest = read_json(summary.with_name("manifest.json"))
    if not manifest.get("summary_sha256"):
        raise TestbedError("Refresh this legacy report with agent-eval report before comparing")
    if sha256_file(summary) != manifest["summary_sha256"]:
        raise TestbedError("Comparison summary has changed")
    evidence = read_json(_verified(root, manifest, "experiment_manifest", "experiment_sha256"))
    report = read_json(summary)
    if evidence["experiment_id"] != report["experiment_id"] or system not in evidence["systems"]:
        raise TestbedError(f"System {system!r} does not belong to this report")
    if not evidence.get("plan"):
        raise TestbedError("Report has no frozen pairing plan")
    grading = None
    scores = {}
    if manifest.get("score_batch"):
        batch = read_json(_verified(root, manifest, "score_batch", "score_batch_sha256"))
        grading = [batch["grader_id"], batch["grader_revision"], batch["grading_hash"]]
        scores = {entry["path"]: entry["sha256"] for entry in batch["scores"]}
    if manifest.get("observations"):
        _verified(root, manifest, "observations", "observations_sha256")
    runtime = None
    if manifest.get("runtime_provenance"):
        runtime = read_json(
            _verified(root, manifest, "runtime_provenance", "runtime_provenance_sha256")
        )
        identity = runtime["identity"]
        model = identity["model"]
        execution = identity["execution"]
    else:
        config = ExperimentConfig.model_validate(
            read_json(_verified(root, manifest, "resolved_config", "resolved_config_sha256"))
        )
        model = config.model_profile.model_dump() if config.model_profile else None
        execution = config.execution.model_dump()
    if model:
        # Credential references are deployment details, not comparison conditions.
        model = {k: v for k, v in model.items() if k not in {"api_key_env", "schema_version"}}
    planned: dict[Key, dict[str, Any]] = {}
    for row in evidence["plan"]:
        if row["system_id"] == system:
            key = (row["task_id"], row["task_revision"], row["repeat_index"])
            if key in planned:
                raise TestbedError("Comparison plan contains duplicate pairing keys")
            planned[key] = row
    rows = {row["run_id"]: row for row in report["rows"] if row["system_id"] == system}
    if set(rows) - {row["run_id"] for row in planned.values()}:
        raise TestbedError("Reported run is outside the comparison plan")
    return Arm(
        summary=summary,
        root=root,
        system=system,
        experiment=evidence["experiment_id"],
        conditions={
            "mode": execution["mode"],
            "wall_time_seconds": execution["wall_time_seconds"],
            "sandbox": execution["sandbox"],
            "model": model,
            "grading": grading,
        },
        runtime=runtime,
        planned=planned,
        rows=rows,
        tasks={(t["task_id"], t["revision"]): t for t in evidence["tasks"]},
        results={r["path"]: r for r in evidence["results"]},
        scores=scores,
    )


def _scalars(row: dict[str, Any]) -> dict[str, Any]:
    stage = row.get("native_log_timing") or {}
    phases = row.get("phases") or {}
    usage = row.get("model_observation") or {}
    score = row["score_status"]
    complete = usage.get("usage_complete")
    return {
        "last_artifact_passed": score == "passed" if score in {"passed", "failed"} else None,
        "qualified_artifact": row.get("artifact_passed"),
        "execution_finished": row["execution_status"] == "finished",
        "native_completed": row.get("native_completed"),
        "first_receipt_seconds": phases.get("first_receipt_seconds"),
        "first_qualified_seconds": row.get("first_qualified_submission_seconds"),
        "first_vote_to_verifier_seconds": stage.get("first_vote_to_verifier_assignment_seconds"),
        "acceptance_complete_seconds": row.get("native_acceptance_complete_seconds"),
        "native_completion_seconds": row.get("native_completion_seconds"),
        "execution_seconds": row["elapsed_seconds"],
        "cleanup_seconds": row.get("cleanup_seconds"),
        "model_requests": usage.get("requests"),
        "input_tokens": usage.get("input_tokens") if complete else None,
        "uncached_input_tokens": (
            usage.get("uncached_input_tokens")
            if complete and usage.get("requests_with_cache_usage") == usage.get("requests")
            else None
        ),
        "output_tokens": usage.get("output_tokens") if complete else None,
    }


def _entry(arm: Arm, key: Key, output: Path) -> dict[str, Any] | None:
    planned = arm.planned.get(key)
    if planned is None:
        return None
    run_id = planned["run_id"]
    row = arm.rows.get(run_id)
    if not row:
        return {"run_id": run_id, "status": "unrecorded", "metrics": {}}
    result_path = contained_path(arm.root, row["result"])
    frozen = arm.results.get(row["result"])
    if not frozen or sha256_file(result_path) != frozen["sha256"]:
        raise TestbedError(f"Comparison result has changed: {result_path}")
    run = RunResult.model_validate(read_json(result_path)).run
    if (run.task_id, run.task_revision, run.repeat_index, run.system_id, run.run_id) != (
        *key,
        arm.system,
        run_id,
    ):
        raise TestbedError("Comparison result identity differs from frozen run plan")
    verify_snapshot(contained_path(arm.root, row["snapshot"]), frozen["snapshot_sha256"])
    if row.get("score"):
        score = contained_path(arm.root, row["score"])
        if sha256_file(score) != arm.scores.get(row["score"]):
            raise TestbedError(f"Comparison scoring evidence has changed: {score}")
    evidence = {
        name: os.path.relpath(contained_path(arm.root, row[name]), output)
        for name in ("result", "score", "snapshot", "framework_events")
        if row.get(name)
    }
    return {
        "run_id": run_id,
        "status": row["execution_status"],
        "verdict": row["verdict"],
        "scenario": row.get("scenario"),
        "artifact_basis": (
            "submissions"
            if row.get("submission_history_complete")
            else "final_snapshot"
            if row.get("submission_history_complete") is None
            else "partial_submission_history"
        ),
        "metrics": _scalars(row),
        "model_observation": row.get("model_observation"),
        "evidence": evidence,
    }


def _pair(left: Arm, right: Arm, key: Key, output: Path, differences: list[str]) -> dict[str, Any]:
    a, b = _entry(left, key, output), _entry(right, key, output)
    reasons = list(differences)
    model_sets = [
        set(((entry or {}).get("model_observation") or {}).get("models", {})) - {"unknown"}
        for entry in (a, b)
    ]
    if all(model_sets) and model_sets[0] != model_sets[1]:
        reasons.append("observed_model")
    if a is None or b is None:
        status = "unpaired"
    elif digest(left.tasks[key[:2]]) != digest(right.tasks[key[:2]]):
        reasons.append("task_spec")
        status = "incompatible"
    elif reasons:
        status = "incompatible"
    elif a["status"] in {"unrecorded", "cancelled"} or b["status"] in {"unrecorded", "cancelled"}:
        status = "incomplete"
    elif "invalid" in {a.get("verdict"), b.get("verdict")}:
        status = "invalid"
    else:
        status = "paired"
    changes = {}
    if status == "paired" and a is not None and b is not None:
        for name, _, _ in METRICS:
            first, second = a["metrics"][name], b["metrics"][name]
            if name == "qualified_artifact" and a["artifact_basis"] != b["artifact_basis"]:
                continue
            if first is not None and second is not None:
                changes[name] = second - first
    return {
        "task_id": key[0],
        "task_revision": key[1],
        "repeat_index": key[2],
        "status": status,
        "incompatible_fields": reasons,
        "left": a,
        "right": b,
        "delta_right_minus_left": changes,
    }


def _metric_summary(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    stats = {}
    for name, label, high in METRICS:
        values = [
            p["delta_right_minus_left"][name] for p in pairs if name in p["delta_right_minus_left"]
        ]
        stats[name] = {
            "label": label,
            "pairs_measured": len(values),
            "median_delta_right_minus_left": median(values) if values else None,
            "right_better": sum(v > 0 if high else v < 0 for v in values),
            "equal": values.count(0),
            "left_better": sum(v < 0 if high else v > 0 for v in values),
        }
    return stats


def _description(arm: Arm, output: Path) -> dict[str, Any]:
    recorded = [_scalars(row) for row in arm.rows.values()]
    outcomes = {}
    for name in (
        "last_artifact_passed",
        "qualified_artifact",
        "execution_finished",
        "native_completed",
    ):
        values = [item[name] for item in recorded if item[name] is not None]
        outcomes[name] = {"passed": sum(values), "observed": len(values)}
    return {
        "experiment_id": arm.experiment,
        "system": arm.system,
        "report": os.path.relpath(arm.summary, output),
        "report_sha256": sha256_file(arm.summary),
        "conditions": arm.conditions,
        "planned_runs": len(arm.planned),
        "observed_outcomes": outcomes,
        "model_usage_coverage": {
            "observed": sum(row.get("model_observation") is not None for row in arm.rows.values()),
            "complete": sum(
                bool((row.get("model_observation") or {}).get("usage_complete"))
                for row in arm.rows.values()
            ),
        },
        "provenance_source": arm.runtime["source"] if arm.runtime else None,
        "runtime_identity": arm.runtime["identity"]["systems"][arm.system] if arm.runtime else None,
    }


def compare(left: Path, right: Path, left_system: str, right_system: str, output: Path) -> Path:
    a, b = _load(left, left_system), _load(right, right_system)
    differences = [key for key, value in a.conditions.items() if b.conditions[key] != value]
    root = output.resolve() / identifier("comparison")
    pairs = [
        _pair(a, b, key, root, differences) for key in sorted(a.planned.keys() | b.planned.keys())
    ]
    counts = dict(Counter(pair["status"] for pair in pairs))
    if not pairs:
        raise TestbedError("No planned runs for the selected systems")
    details = {
        "schema_version": "1",
        "left": _description(a, root),
        "right": _description(b, root),
        "condition_differences": differences,
        "pair_counts": counts,
        "metrics": _metric_summary(pairs),
        "pairs": pairs,
    }
    groups: dict[str, list[dict[str, Any]]] = {}
    for pair in pairs:
        side = pair["left"] or pair["right"] or {}
        if scenario := side.get("scenario"):
            groups.setdefault(scenario, []).append(pair)
    details["scenarios"] = {
        scenario: {
            "pair_counts": dict(Counter(pair["status"] for pair in group)),
            "metrics": _metric_summary(group),
        }
        for scenario, group in groups.items()
    }
    write_json_new(root / "summary.json", details)
    stream = io.StringIO()
    csv_out = csv.writer(stream)
    names = [m[0] for m in METRICS]
    csv_out.writerow(
        [
            "task_id",
            "task_revision",
            "repeat_index",
            "status",
            "left_status",
            "right_status",
            *(f"{side}_{name}" for name in names for side in ("left", "right", "delta")),
        ]
    )
    for pair in pairs:
        left_entry, right_entry = pair["left"] or {}, pair["right"] or {}
        csv_out.writerow(
            [
                pair["task_id"],
                pair["task_revision"],
                pair["repeat_index"],
                pair["status"],
                left_entry.get("status"),
                right_entry.get("status"),
                *(
                    value
                    for name in names
                    for value in (
                        left_entry.get("metrics", {}).get(name),
                        right_entry.get("metrics", {}).get(name),
                        pair["delta_right_minus_left"].get(name),
                    )
                ),
            ]
        )
    write_new(root / "pairs.csv", stream.getvalue().encode())
    write_new(root / "summary.md", _markdown(details).encode())
    return root


def _markdown(details: dict[str, Any]) -> str:
    a, b = details["left"], details["right"]
    lines = [
        "# Agent Testbed — Paired comparison",
        "",
        f"Left **{a['system']}** · [report](<{a['report']}>)",
        f"Right **{b['system']}** · [report](<{b['report']}>)",
        "",
        "Pair counts · "
        + " · ".join(f"{key} {count}" for key, count in details["pair_counts"].items()),
        "",
        "[Per-pair CSV](pairs.csv) · [Evidence and values](summary.json)",
        "",
    ]
    if details["condition_differences"]:
        lines += ["Different conditions · " + ", ".join(details["condition_differences"]), ""]
    if any(arm["provenance_source"] != "frozen_at_start" for arm in (a, b)):
        lines += [
            "Historical records carry declarations and available contemporaneous hashes.",
            "Artifact scope uses the final snapshot when submission history is unavailable.",
            "",
        ]
    lines += ["| Outcome | Left observed | Right observed |", "|---|---:|---:|"]
    for name, label, _ in METRICS[:4]:
        first, second = (arm["observed_outcomes"][name] for arm in (a, b))
        cells = [
            f"{row['passed']}/{row['observed']}" if row["observed"] else "—"
            for row in (first, second)
        ]
        lines.append(f"| {label} | {cells[0]} | {cells[1]} |")
    first, second = (arm["model_usage_coverage"] for arm in (a, b))
    lines.append(
        f"| Complete gateway token usage | {first['complete']}/{first['observed']} "
        f"| {second['complete']}/{second['observed']} |"
    )
    lines += [
        "",
        "| Metric | Pairs measured | Median right minus left | "
        "Left better | Equal | Right better |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for metric in details["metrics"].values():
        delta = metric["median_delta_right_minus_left"]
        display = f"{delta:+.3g}" if delta is not None else "—"
        lines.append(
            f"| {metric['label']} | {metric['pairs_measured']} | {display} | "
            f"{metric['left_better']} | {metric['equal']} | {metric['right_better']} |"
        )
    return "\n".join(lines) + "\n"
