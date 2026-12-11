"""Versioned, evidence-linked JSON/Markdown reports with explicit missing values."""

import json
import math
import os
from collections import Counter
from datetime import datetime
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
    read_bytes,
    read_json,
    sha256_file,
    write_json_new,
    write_new,
)
from agent_testbed.observations import attempt_observation, read_observations
from agent_testbed.provenance import load_report_provenance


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
    projects = [row["native_completed"] for row in rows if row.get("native_completed") is not None]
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
        "native_completed": sum(projects),
        "native_observed": len(projects),
        "native_completion_rate": sum(projects) / len(projects) if projects else None,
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


def _event_time(value: float | str | None, fallback: float) -> float:
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            pass
    return fallback


def _native_metrics(root: Path, result: RunResult, qualified: float | None) -> dict[str, Any]:
    started = result.execution_started_at_epoch
    if result.framework_events is None or started is None:
        if result.framework_log:
            path = contained_path(root, result.framework_log)
            if result.evidence_hashes.get(path.name) == sha256_file(path):
                log = read_json(path)
                terminal = log.get("project", {}).get("lifecycle", {}).get("status")
                if log.get("framework") == "bb" and terminal in {
                    "succeeded",
                    "failed",
                    "cancelled",
                }:
                    return {
                        "native_completed": result.execution_status == "finished"
                        and terminal == "succeeded",
                        "native_completion_source": "framework_terminal_snapshot",
                    }
        return {}
    path = contained_path(root, result.framework_events)
    events = [json.loads(line) for line in read_bytes(path).splitlines()]
    project = [event for event in events if event["kind"] == "project"]
    completed = next((event for event in project if event.get("status") == "succeeded"), None)
    ended = started + result.elapsed_seconds
    cutoff = [event for event in events if event["at_epoch"] <= ended]
    acceptance = []
    for event in cutoff:
        if event["kind"] == "acceptance":
            acceptance.append(event)
        elif event["kind"] == "acceptance_response" and "acceptance" in event:
            acceptance.append(event["acceptance"])
    last_acceptance = acceptance[-1] if acceptance else {}
    confirmations = [
        event
        for event in cutoff
        if event["kind"] == "acceptance_response" and event.get("http_status") == 200
    ]
    first_vote = next(
        (
            event["at_epoch"]
            for event in confirmations
            if event.get("stage", {}).get("confirmations") == 1
        ),
        None,
    )
    quorum = next(
        (event for event in confirmations if event.get("acceptance", {}).get("complete")),
        None,
    )
    owner_events = [event for event in cutoff if event["kind"] == "delivery_owners"]
    owner_tasks = owner_events[-1]["tasks"] if owner_events else []
    attempts = {
        event["started_at_epoch"]
        for event in events
        if event["kind"] in {"delivery_request", "delivery_response"}
        and event["started_at_epoch"] <= ended
    }
    responses = [
        event
        for event in events
        if event["kind"] == "delivery_response"
        and event["started_at_epoch"] in attempts
        and event.get("http_status") is not None
    ]
    delivery = [
        event
        for event in cutoff
        if event["kind"] in {"delivery", "delivery_response"} and "state" in event
    ]
    passed = next(
        (
            event
            for event in events
            if event.get("state", {}).get("status") == "passed"
            and _event_time(event["state"].get("checked_at"), event["at_epoch"]) <= ended
        ),
        None,
    )
    completed_seconds = (
        max(0.0, _event_time(completed.get("goal_closed_at"), completed["at_epoch"]) - started)
        if completed
        else None
    )
    native_completed = result.execution_status == "finished" and completed is not None
    if native_completed:
        step = "succeeded"
    elif not acceptance:
        step = "unknown"
    elif not last_acceptance.get("complete"):
        step = "acceptance"
    elif not delivery or not delivery[-1]["state"].get("status"):
        step = (
            "delivery_queued"
            if any(task["status"] == "open" for task in owner_tasks)
            else "delivery_submission"
        )
    elif delivery[-1]["state"]["status"] != "passed":
        step = "delivery_validation"
    elif delivery[-1].get("reviewable") is False:
        step = "delivery_binding"
    elif any(event["kind"] == "project" and event["status"] == "reviewing" for event in cutoff):
        step = "final_review"
    else:
        step = "project_closeout"
    return {
        "native_completed": native_completed if project else None,
        "native_completion_seconds": completed_seconds if native_completed else None,
        "native_completion_time_source": (
            ("goal_updated_at" if completed and completed.get("goal_closed_at") else "observed")
            if native_completed
            else None
        ),
        "native_stage_at_end": step,
        "native_first_vote_seconds": first_vote - started if first_vote is not None else None,
        "native_acceptance_complete_seconds": (
            _event_time(quorum.get("stage", {}).get("confirmed_at"), quorum["at_epoch"]) - started
            if quorum
            else None
        ),
        "native_acceptance_confirmed": last_acceptance.get("confirmed"),
        "native_acceptance_required": last_acceptance.get("required"),
        "native_acceptance_stages": last_acceptance.get("stages"),
        "delivery_owners_at_end": owner_tasks or None,
        "delivery_attempts": len(attempts),
        "delivery_retries": max(0, len(attempts) - 1),
        "delivery_http_ok": sum(200 <= event["http_status"] < 300 for event in responses),
        "delivery_without_http_response": len(attempts) - len(responses),
        "delivery_validation_passed": bool(passed) if delivery or passed else None,
        "delivery_validation_seconds": (
            max(0.0, _event_time(passed["state"].get("checked_at"), passed["at_epoch"]) - started)
            if passed
            else None
        ),
        "post_submission_closeout_seconds": (
            max(0.0, completed_seconds - qualified)
            if native_completed and completed_seconds is not None and qualified is not None
            else None
        ),
        "post_submission_observed_seconds": (
            max(0.0, result.elapsed_seconds - qualified)
            if not native_completed and qualified is not None
            else None
        ),
    }


def report_experiment(
    root: Path,
    score_batch: Path | None = None,
    *,
    observations: Path | None = None,
    provenance: Path | None = None,
) -> Path:
    root = root.resolve()
    manifest = read_json(root / "experiment.json")
    runtime = load_report_provenance(root, provenance, manifest)
    telemetry = (
        read_observations(root, observations, manifest["experiment_id"]) if observations else None
    )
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
        entry_observation = telemetry["attempts"].get(result.attempt_id) if telemetry else None
        if entry_observation and entry_observation["result_sha256"] != entry["sha256"]:
            raise TestbedError("Model observation refers to a different result")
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
                "framework_events": result.framework_events,
                "score": str(score_and_path[1].relative_to(root)) if score_and_path else None,
                **attempt_observation(
                    root, path, result, entry_observation["metrics"] if entry_observation else None
                ),
                "native_log_timing": entry_observation.get("native_timing")
                if entry_observation
                else None,
                **submissions,
                **_native_metrics(root, result, submissions["first_qualified_submission_seconds"]),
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
        "runtime_provenance": runtime[1] if runtime else None,
        "observation_import": (
            {
                key: telemetry[key]
                for key in ("audit_sha256", "unmatched_requests", "ambiguous_requests")
            }
            if telemetry
            else None
        ),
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
    summary_path = report / "summary.json"
    write_json_new(summary_path, summary)
    resolved_config = root / "config.resolved.json"
    write_json_new(
        report / "manifest.json",
        {
            "experiment_sha256": sha256_file(evidence_manifest),
            "summary_sha256": sha256_file(summary_path),
            "resolved_config": resolved_config.name if resolved_config.is_file() else None,
            "resolved_config_sha256": (
                sha256_file(resolved_config) if resolved_config.is_file() else None
            ),
            "experiment_manifest": str(evidence_manifest.relative_to(root)),
            "score_batch": str(score_batch.relative_to(root)) if score_batch else None,
            "score_batch_sha256": sha256_file(score_batch) if score_batch else None,
            "observations": str(observations.resolve().relative_to(root)) if observations else None,
            "observations_sha256": sha256_file(observations) if observations else None,
            "runtime_provenance": str(runtime[0].relative_to(root)) if runtime else None,
            "runtime_provenance_sha256": sha256_file(runtime[0]) if runtime else None,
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
    if runtime:
        path, identity = runtime
        systems = identity["identity"]["systems"]
        lines.extend(
            [
                "",
                f"[Execution provenance](<{os.path.relpath(path, report)}>) "
                f"(`{identity['source']}`)",
            ]
        )
        for system, recorded in systems.items():
            if binary := recorded["files"].get("binary"):
                lines.append(f"- {_md(system)} binary SHA-256 `{binary['sha256']}`")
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
    if any(row["model_observation"] is not None for row in rows):
        if observations:
            link = os.path.relpath(observations.resolve(), report)
            lines.extend(["", f"[Imported model observation](<{link}>)"])
        lines += [
            "",
            "## Gateway measurements during execution",
            "",
            "| System | Runs observed | Requests | With token usage "
            "| Input | Cached input | Output |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for system in summary["systems"]:
            observed = [
                row["model_observation"]
                for row in rows
                if row["system_id"] == system and row["model_observation"] is not None
            ]
            totals = []
            for key in (
                "requests",
                "requests_with_usage",
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
            ):
                known = [m[key] for m in observed if m[key] is not None]
                totals.append(str(sum(known)) if known else "—")
            lines.append(f"| {_md(system)} | {len(observed)} | {' | '.join(totals)} |")
        lines += ["", "Token totals include only values reported by the gateway."]
        lines += [
            "",
            "| Task | System | Repeat | Unfinished requests | In flight (s) |",
            "|---|---|---:|---:|---:|",
        ]
        for row in rows:
            measurement = row["model_observation"]
            if measurement is None:
                continue
            seconds = measurement["observed_in_flight_seconds"]
            lower_bound = measurement["in_flight_lower_bound_seconds"]
            timing = _seconds(seconds)
            if seconds is None and lower_bound is not None:
                displayed_bound = math.floor(lower_bound * 100) / 100
                timing = f"≥{_seconds(displayed_bound)}" if displayed_bound else ">0"
            lines.append(
                f"| {_md(row['task_id'])} | {_md(row['system_id'])} | {row['repeat_index']} "
                f"| {measurement['unfinished_requests']} | {timing} |"
            )
        lines += [
            "",
            "In-flight time merges overlapping requests within the execution window. "
            "`≥` and `>0` mark measured lower bounds. `—` marks unavailable timing.",
        ]
    if any(
        row["submission_history_complete"] is not None or row.get("native_completed") is not None
        for row in rows
    ):
        lines.extend(
            [
                "",
                "## Artifact and native completion",
                "",
                "| System | Runs with a qualified artifact | Native projects completed |",
                "|---|---:|---:|",
            ]
        )
        for system, stats in summary["systems"].items():
            artifacts = f"{stats['artifact_passed']}/{stats['artifact_scored']}"
            native = (
                f"{stats['native_completed']}/{stats['native_observed']}"
                if stats["native_observed"]
                else "—"
            )
            lines.append(f"| {_md(system)} | {artifacts} | {native} |")
        lines.extend(
            [
                "",
                "| Task | System | Repeat | First qualified (s) | "
                "Delivery HTTP success / attempts | Retries | "
                "Delivery check passed | Native completed (s) | Post-submission closeout (s) "
                "| Observed after submission (s) | Stage at end |",
                "|---|---|---:|---:|---:|---:|---|---:|---:|---:|---|",
            ]
        )
        for row in rows:
            delivery_attempts = row.get("delivery_attempts")
            http_ok = (
                f"{row['delivery_http_ok']}/{delivery_attempts}"
                if delivery_attempts is not None
                else "—"
            )
            validation = row.get("delivery_validation_passed")
            checked = "—" if validation is None else "yes" if validation else "no"
            lines.append(
                f"| {_md(row['task_id'])} | {_md(row['system_id'])} | {row['repeat_index']} "
                f"| {_seconds(row['first_qualified_submission_seconds'])} | {http_ok} "
                f"| {row.get('delivery_retries', '—')} | {checked} "
                f"| {_seconds(row.get('native_completion_seconds'))} "
                f"| {_seconds(row.get('post_submission_closeout_seconds'))} "
                f"| {_seconds(row.get('post_submission_observed_seconds'))} "
                f"| {row.get('native_stage_at_end', '—')} |"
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
        for key in (
            "result",
            "snapshot",
            "inspect_log",
            "framework_log",
            "framework_events",
            "tool_events",
            "score",
        ):
            if row[key]:
                relative = os.path.relpath(root / row[key], report)
                links.append(f"[{key}](<{relative}>)")
        cleanup = row["cleanup_seconds"]
        cleanup_value = f"{cleanup:.2f}" if cleanup is not None else "—"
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
