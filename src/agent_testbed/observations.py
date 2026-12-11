"""Model metering and execution windows shared by live and imported reports."""

import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_testbed.contracts import RunResult
from agent_testbed.io import (
    TestbedError,
    contained_path,
    digest,
    identifier,
    read_bytes,
    read_json,
    sha256_file,
    write_json_new,
)
from agent_testbed.model_gateway import JOURNAL, gateway_parameters


def _time(value: Any) -> float | None:
    return float(value) if type(value) in {float, int} and math.isfinite(value) else None


def execution_window(path: Path, result: RunResult) -> tuple[float, float]:
    start = result.execution_started_at_epoch
    if start is None:
        request = path.with_name("request.json")
        if request.is_file():
            data = read_json(request)
            deadline = _time(data.get("deadline"))
            budget = _time(data.get("wall_time_seconds"))
            if deadline is not None and budget is not None:
                start = deadline - budget
    if start is None:
        start = datetime.fromisoformat(result.started_at).timestamp()
    return start, start + result.elapsed_seconds


def _records(data: bytes) -> list[dict[str, Any]]:
    calls: dict[str, dict[str, Any]] = {}
    for index, line in enumerate(data.splitlines(keepends=True), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if not line.endswith(b"\n"):
                # A gateway killed mid-write may leave an incomplete final event.
                break
            raise TestbedError(f"Invalid model journal JSON at line {index}") from None
        if not isinstance(row, dict) or row.get("request") is None:
            raise TestbedError(f"Missing model request identity at line {index}")
        key = str(row["request"])
        prior = calls.setdefault(key, {})
        if not prior or "started_at" not in row:
            prior.update(row)
        else:
            raise TestbedError(f"Duplicate model request identity at line {index}")
    if any(_time(row.get("started_at")) is None for row in calls.values()):
        raise TestbedError("Model journal contains a completion without a request")
    return list(calls.values())


def _total(usage: list[dict[str, Any]], key: str) -> tuple[int | None, int]:
    counts = [row[key] for row in usage if type(row.get(key)) is int and row[key] >= 0]
    return sum(counts) if counts else None, len(counts)


def _interval_union(intervals: list[tuple[float, float]]) -> float:
    last = -math.inf
    seconds = 0.0
    for start, end in sorted(intervals):
        if end > max(last, start):
            seconds += end - max(last, start)
            last = end
    return seconds


def model_metrics(
    calls: list[dict[str, Any]], start: float, end: float, *, source: str
) -> dict[str, Any]:
    during = [call for call in calls if start <= call["started_at"] <= end]
    admitted = [call for call in during if call.get("admitted") is not False]
    usage = [call.get("usage") or {} for call in admitted]
    inputs, input_count = _total(usage, "prompt_tokens")
    outputs, output_count = _total(usage, "completion_tokens")
    cache_rows = [
        {
            "cached_tokens": row.get(
                "cached_tokens", (row.get("prompt_tokens_details") or {}).get("cached_tokens")
            )
        }
        for row in usage
    ]
    cached, cache_count = _total(cache_rows, "cached_tokens")
    intervals = []
    unfinished = 0
    for call in admitted:
        began = call["started_at"]
        finish = _time(call.get("finished_at"))
        if finish is None or finish < began:
            unfinished += 1
            finish = _time(call.get("headers_received_at"))
        if finish is not None and finish >= began:
            intervals.append((began, min(end, finish)))
    known_seconds = _interval_union(intervals)
    requests_with_usage = sum(
        type(row.get("prompt_tokens")) is int
        and row["prompt_tokens"] >= 0
        and type(row.get("completion_tokens")) is int
        and row["completion_tokens"] >= 0
        for row in usage
    )
    policies: dict[str, dict[str, Any]] = {}
    for call in admitted:
        requested_parameters = call.get("parameters")
        if isinstance(requested_parameters, dict):
            parameters = gateway_parameters(requested_parameters)
            fingerprint = digest(parameters)
            policy = policies.setdefault(fingerprint, {"parameters": parameters, "requests": 0})
            policy["requests"] += 1
    return {
        "source": source,
        "requests": len(admitted),
        "denied_requests": len(during) - len(admitted),
        "denied_reasons": dict(
            Counter(
                call.get("denial_reason") or "unknown"
                for call in during
                if call.get("admitted") is False
            )
        ),
        "outside_execution_requests": len(calls) - len(during),
        "http_failures": sum(
            type(call.get("status")) is int and call["status"] >= 400 for call in admitted
        ),
        "disconnected_requests": sum("client_disconnected_at" in call for call in admitted),
        "transport_errors": sum("relay_error" in call for call in admitted),
        "unfinished_requests": unfinished,
        "requests_with_usage": requests_with_usage,
        "input_tokens": inputs if admitted else 0,
        "output_tokens": outputs if admitted else 0,
        "cached_input_tokens": cached if admitted else 0,
        "uncached_input_tokens": (
            inputs - cached
            if cache_count == input_count
            and cached is not None
            and inputs is not None
            and cached <= inputs
            else None
        ),
        "requests_with_cache_usage": cache_count,
        "usage_complete": input_count == output_count == len(admitted),
        "observed_in_flight_seconds": None if unfinished else known_seconds,
        "in_flight_lower_bound_seconds": known_seconds if known_seconds or not unfinished else None,
        "first_request_seconds": min(
            (call["started_at"] - start for call in admitted), default=None
        ),
        "models": dict(Counter(call.get("model") or "unknown" for call in admitted)),
        "observed_model_parameters": list(policies.values()),
        "roles": dict(Counter(call.get("task_role") or "unknown" for call in admitted)),
        "role_attribution": "reported_prompt_label",
    }


def attempt_observation(
    root: Path, path: Path, result: RunResult, imported: dict[str, Any] | None
) -> dict[str, Any]:
    start, end = execution_window(path, result)
    first_receipt = None
    if result.tool_events:
        tool_path = contained_path(root, result.tool_events)
        if result.evidence_hashes.get(tool_path.name) == sha256_file(tool_path):
            receipts = [
                row["at"] - start
                for row in read_json(tool_path)
                if row.get("operation") == "submit_artifacts"
                and row.get("result") == "accepted"
                and start <= row["at"] <= end
            ]
            first_receipt = min(receipts, default=None)
    gateway = imported
    if JOURNAL in result.evidence_hashes:
        gateway = model_metrics(
            _records(read_bytes(path.with_name(JOURNAL))), start, end, source="attempt_gateway"
        )
    elif gateway is not None and "in_flight_lower_bound_seconds" not in gateway:
        # Legacy imports counted only completed intervals. Keep the original import immutable.
        known_seconds = gateway["observed_in_flight_seconds"]
        unfinished = gateway["unfinished_requests"]
        gateway = {
            **gateway,
            "observed_in_flight_seconds": None if unfinished else known_seconds,
            "in_flight_lower_bound_seconds": known_seconds
            if known_seconds or not unfinished
            else None,
        }
    phases = {
        "pre_execution_seconds": max(
            0.0, start - datetime.fromisoformat(result.started_at).timestamp()
        ),
        "execution_seconds": result.elapsed_seconds,
        "first_receipt_seconds": first_receipt,
        "cleanup_seconds": result.cleanup_seconds,
    }
    return {"model_observation": gateway, "phases": phases}


def _native_log(path: Path, start: float, end: float) -> dict[str, Any] | None:
    log = path.with_name("bb-server.log")
    if not log.is_file():
        return None
    raw = read_bytes(log)
    zone = None
    votes = []
    verifiers = []
    for line in raw.decode(errors="replace").splitlines():
        if line.startswith("{"):
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row.get("time", ""))
            except (ValueError, TypeError, AttributeError):
                continue
            if at.tzinfo is None:
                continue
            zone = at.tzinfo
            timestamp = at.timestamp()
            if (
                start <= timestamp <= end
                and row.get("method") == "POST"
                and row.get("uri") == "/api/agent/acceptance/confirm"
                and row.get("status") == 200
            ):
                votes.append(timestamp)
        elif zone and "spawned agent" in line and "role=" in line and "verifier" in line:
            event = re.sub(r"\x1b\[[0-9;]*m", "", line)
            if not re.search(r"spawned agent child=T-\d+ .*\brole=verifier\b", event):
                continue
            try:
                timestamp = (
                    datetime.fromisoformat(event.split()[0].replace("_", "T", 1))
                    .replace(tzinfo=zone)
                    .timestamp()
                )
            except ValueError:
                continue
            if start <= timestamp <= end:
                verifiers.append(timestamp)
    return {
        "source": "bb_access_log",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "first_acceptance_http_ok_seconds": votes[0] - start if votes else None,
        "second_acceptance_http_ok_seconds": votes[1] - start if len(votes) > 1 else None,
        "first_verifier_assignment_seconds": min(verifiers) - start if verifiers else None,
        "first_vote_to_verifier_assignment_seconds": (
            min(verifiers) - votes[0] if votes and verifiers else None
        ),
    }


def import_observations(root: Path, audit: Path) -> Path:
    root = root.resolve()
    manifest = read_json(root / "experiment.json")
    attempts = []
    for entry in manifest["results"]:
        path = contained_path(root, entry["path"])
        if sha256_file(path) != entry["sha256"]:
            raise TestbedError("Cannot import measurements for a changed run result")
        result = RunResult.model_validate(read_json(path))
        lower, upper = execution_window(path, result)
        attempts.append((result, entry["sha256"], lower, upper, path))
    content = read_bytes(audit)
    calls = _records(content)
    by_attempt: dict[str, list[dict[str, Any]]] = {item[0].attempt_id: [] for item in attempts}
    unmatched = 0
    ambiguous = 0
    for call in calls:
        at = call["started_at"]
        matched = [
            r.attempt_id
            for r, _, start, end, _ in attempts
            if (not call.get("attempt_id") or call["attempt_id"] == r.attempt_id)
            and start <= at <= end
        ]
        if len(matched) == 1:
            by_attempt[matched[0]].append(call)
        elif not matched:
            unmatched += 1
        else:
            ambiguous += 1
    bundle = {
        "schema_version": "1",
        "experiment_id": manifest["experiment_id"],
        "audit_sha256": hashlib.sha256(content).hexdigest(),
        "unmatched_requests": unmatched,
        "ambiguous_requests": ambiguous,
        "attempts": {
            r.attempt_id: {
                "result_sha256": result_hash,
                "native_timing": _native_log(path, start, end),
                # Absence of rows in a legacy audit is insufficient to claim zero calls.
                "metrics": model_metrics(
                    by_attempt[r.attempt_id], start, end, source="imported_gateway"
                )
                if by_attempt[r.attempt_id]
                else None,
            }
            for r, result_hash, start, end, path in attempts
        },
    }
    path = root / "observations" / identifier("observation") / "manifest.json"
    write_json_new(path, {**bundle, "integrity": digest(bundle)})
    return path


def read_observations(root: Path, path: Path, experiment_id: str) -> dict[str, Any]:
    relative = path.absolute()
    if not relative.is_relative_to(root / "observations"):
        raise TestbedError("Model observations must belong to this experiment")
    safe_path = contained_path(root, relative.relative_to(root).as_posix())
    body: dict[str, Any] = read_json(safe_path)
    integrity = body.pop("integrity", None)
    if body["experiment_id"] != experiment_id or integrity != digest(body):
        raise TestbedError("Model observation identity or integrity mismatch")
    return body
