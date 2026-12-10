import json
from pathlib import Path

from agent_testbed.bb_evidence import BBTimeline, _response_event
from agent_testbed.contracts import RunResult
from agent_testbed.reports import _native_metrics


def test_delivery_http_success_does_not_imply_validation_and_errors_are_redacted(
    tmp_path: Path,
) -> None:
    timeline = BBTimeline(tmp_path / "bb-events.jsonl")
    secret = "private-task-token"
    payload = {"data": {"status": "failed", "error": f"missing manifest; Bearer {secret}"}}
    _response_event(timeline, "delivery_response", 200, json.dumps(payload).encode(), 1.0, secret)
    payload = {"error": "the stage plan is not complete"}
    _response_event(timeline, "delivery_response", 400, json.dumps(payload).encode(), 2.0, secret)
    payload = {"data": {"status": "passed", "version": 3}}
    _response_event(timeline, "delivery_response", 200, json.dumps(payload).encode(), 3.0, secret)

    raw = timeline.path.read_text()
    assert secret not in raw
    assert "missing manifest" in raw and "the stage plan is not complete" in raw
    observed = [json.loads(line) for line in raw.splitlines()]
    assert [(row["http_status"], row["validation_passed"]) for row in observed] == [
        (200, False),
        (400, None),
        (200, True),
    ]


def test_native_metrics_keep_a_queued_owner_and_an_unanswered_delivery_separate(
    tmp_path: Path,
) -> None:
    events = [
        {"kind": "project", "status": "running", "at_epoch": 10},
        {"kind": "acceptance", "complete": False, "at_epoch": 11},
        {"kind": "acceptance_response", "acceptance": {"complete": True}, "at_epoch": 12},
        {"kind": "delivery_owners", "tasks": [{"id": "T-3", "status": "open"}], "at_epoch": 13},
        {"kind": "delivery_request", "started_at_epoch": 14, "at_epoch": 14},
        {"kind": "project", "status": "cancelled", "at_epoch": 16},
    ]
    path = tmp_path / "bb-events.jsonl"
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    result = RunResult.model_construct(
        execution_started_at_epoch=10,
        elapsed_seconds=5,
        execution_status="timed_out",
        framework_events=path.name,
    )
    metrics = _native_metrics(tmp_path, result, 1)
    assert metrics["native_stage_at_end"] == "delivery_queued"
    assert metrics["delivery_attempts"] == metrics["delivery_without_http_response"] == 1
    assert metrics["delivery_http_ok"] == 0
    assert metrics["delivery_validation_passed"] is None
    assert metrics["native_completed"] is False
    assert metrics["post_submission_observed_seconds"] == 4
