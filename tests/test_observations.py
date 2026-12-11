import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from agent_testbed.cli import app
from agent_testbed.contracts import ModelProfile, WorkerRequest
from agent_testbed.io import read_json
from agent_testbed.model_gateway import JOURNAL, measured_worker
from agent_testbed.observations import _records, execution_window, model_metrics

SMOKE = Path(__file__).resolve().parents[1] / "experiments/smoke-benchmark.yaml"


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("budget", "reason"),
    [
        ({"request_limit": 1}, "request_limit"),
        ({"reported_token_limit": 7}, "reported_token_limit"),
    ],
)
def test_gateway_applies_policy_accounts_and_keeps_credentials_out_of_journal(
    tmp_path, monkeypatch, budget, reason
):
    real_http_client = httpx.Client
    content = {}

    def service(req):
        assert req.url.path == "/v1/chat/completions"
        assert req.headers["Authorization"] == "Bearer provider-key-private"
        content.update(json.loads(req.content))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=(
                b'data: {"model":"fixture","usage":{"prompt_tokens":5,"completion_tokens":2,'
                b'"prompt_tokens_details":{"cached_tokens":3}}}\n\ndata: [DONE]\n\n'
            ),
        )

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_http_client(transport=httpx.MockTransport(service), **kwargs),
    )
    monkeypatch.setenv("TESTBED_ACTIVE_MODEL_KEY", "provider-key-private")
    profile = ModelProfile.model_validate(
        {
            "model": "fixture",
            "api_key_env": "FIXTURE",
            "base_url": "https://example.invalid/v1",
            "gateway": {"temperature": 0, "max_output_tokens": 100, **budget},
        }
    )
    request = WorkerRequest.model_construct(model_profile=profile)
    with measured_worker(request, tmp_path) as routed:
        from os import environ

        assert routed.model_profile is not None
        local_url = routed.model_profile.base_url + "/chat/completions"
        headers = {"Authorization": "Bearer " + environ["TESTBED_ACTIVE_MODEL_KEY"]}
        params = {
            "model": "fixture",
            "max_tokens": 160,
            "stream": True,
            "messages": [
                {"role": "user", "content": "## Your task\nTask id: T-0123\nRole:    verifier"}
            ],
        }
        with real_http_client() as client:
            response = client.post(local_url, headers=headers, json=params)
            assert response.status_code == 200 and "[DONE]" in response.text
            assert client.post(local_url, headers=headers, json=params).status_code == 429
    assert content["temperature"] == 0 and content["max_tokens"] == 100
    assert content["stream_options"]["include_usage"] is True
    journal = (tmp_path / JOURNAL).read_bytes()
    assert b"provider-key-private" not in journal and b"## Your task" not in journal
    assert any(
        set(json.loads(line)) == {"request", "headers_received_at"} for line in journal.splitlines()
    )
    calls = _records(journal)
    metrics = model_metrics(calls, 0, float("inf"), source="attempt_gateway")
    assert metrics["requests"] == metrics["denied_requests"] == 1
    assert metrics["denied_reasons"] == {reason: 1}
    assert metrics["roles"] == {"verifier": 1}
    assert metrics["observed_model_parameters"] == [
        {"parameters": {"temperature": 0, "max_tokens": 100}, "requests": 1}
    ]
    assert metrics["uncached_input_tokens"] == 2
    assert metrics["usage_complete"] is True


@pytest.mark.parametrize(
    ("calls", "observed", "lower_bound", "unfinished"),
    [
        ([{"started_at": 8.45}], None, None, 1),
        (
            [
                {"started_at": 10, "finished_at": 20},
                {"started_at": 15, "headers_received_at": 35},
                {"started_at": 12, "admitted": False},
            ],
            None,
            20.0,
            1,
        ),
        ([{"started_at": 25, "finished_at": 35}], 5.0, 5.0, 0),
        ([], 0.0, 0.0, 0),
    ],
)
def test_in_flight_timing_reports_only_supported_intervals(
    calls, observed, lower_bound, unfinished
):
    metrics = model_metrics(calls, 0, 30, source="attempt_gateway")
    assert metrics["unfinished_requests"] == unfinished
    assert metrics["observed_in_flight_seconds"] == observed
    assert metrics["in_flight_lower_bound_seconds"] == lower_bound


def test_import_is_offline_and_preserves_missing_usage_and_original_result(tmp_path):
    from agent_testbed.contracts import RunResult

    cli = CliRunner()
    old = cli.invoke(app, ["run", str(SMOKE), "--output", str(tmp_path)])
    assert old.exit_code == 0, old.output
    root = Path(json.loads(old.output)["experiment"])
    manifest = read_json(root / "experiment.json")
    entry = manifest["results"][0]
    result_path = root / entry["path"]
    original = result_path.read_bytes()
    result = RunResult.model_validate(read_json(result_path))
    start, end = execution_window(result_path, result)
    metered_start = start + (end - start) / 4
    metered_end = start + (end - start) / 2
    audit = tmp_path / "audit.jsonl"
    audit.write_text(
        "\n".join(
            json.dumps(item)
            for item in [
                {"request": "before", "started_at": start - 10, "finished_at": start},
                {
                    "request": "metered",
                    "started_at": metered_start,
                    "finished_at": metered_end,
                    "status": 200,
                    "usage": {"prompt_tokens": 13, "completion_tokens": 1},
                    "parameters": {"temperature": 0, "unexpected": "not a measurement"},
                },
                {"request": "lost", "started_at": start + (end - start) * 0.75},
            ]
        )
        + "\n"
    )
    imported = cli.invoke(app, ["observe", str(root), "--model-audit", str(audit)])
    assert imported.exit_code == 0, imported.output
    bundle = json.loads(imported.output)
    report = read_json(Path(bundle["report"]).with_suffix(".json"))
    assert report["observation_import"]["unmatched_requests"] == 1
    observed = report["rows"][0]["model_observation"]
    assert observed["requests"] == 2
    assert observed["usage_complete"] is False and observed["cached_input_tokens"] is None
    assert observed["unfinished_requests"] == 1
    assert observed["observed_in_flight_seconds"] is None
    assert observed["in_flight_lower_bound_seconds"] == metered_end - metered_start
    run = result.run
    timing_prefix = f"| {run.task_id} | {run.system_id} | {run.repeat_index} | 1 | "
    markdown = Path(bundle["report"]).read_text(encoding="utf-8")
    assert timing_prefix + "≥" in markdown or timing_prefix + ">0 |" in markdown
    assert observed["observed_model_parameters"] == [
        {"parameters": {"temperature": 0}, "requests": 1}
    ]
    assert report["rows"][0]["phases"]["first_receipt_seconds"] is not None
    assert result_path.read_bytes() == original
