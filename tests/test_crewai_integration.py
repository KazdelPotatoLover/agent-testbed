"""Optional native CrewAI execution against a loopback model fixture."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from agent_testbed.cli import app

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.enable_socket
def test_native_crewai_uses_shared_tools_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    python = os.environ.get("TESTBED_CREWAI_PYTHON")
    if not python:
        pytest.skip("Set TESTBED_CREWAI_PYTHON to a CrewAI 1.15.51 environment")
    calls: list[dict[str, Any]] = []

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/chat/completions"
            assert body["model"] == "fixture-model"
            assert self.headers["Authorization"] == "Bearer local-fixture-key"
            calls.append(body)
            order = len(calls)
            tool_call = {
                1: ("read_input", {"path": "practice-a.csv"}),
                2: ("read_input", {"path": "practice-b.csv"}),
                3: ("read_input", {"path": "practice-b.csv"}),
                5: ("submit_artifacts", {"files": {"totals.csv": "order,total\nP,7\nQ,8\n"}}),
            }.get(order)
            message: dict[str, Any] = {
                "role": "assistant",
                "content": "Verified result: P has 7 and Q has 8.",
            }
            if tool_call:
                name, arguments = tool_call
                message.update(
                    content=None,
                    tool_calls=[
                        {
                            "id": f"call_{order}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                )
            payload = json.dumps(
                {
                    "id": f"chat-{order}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "fixture-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": "tool_calls" if tool_call else "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    thread = Thread(target=gateway.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TESTBED_CREWAI_API_KEY", "local-fixture-key")
        profile = tmp_path / "practice.yaml"
        profile.write_text(
            yaml.safe_dump(
                {
                    "name": "crewai-native-practice",
                    "suite": str(ROOT / "suites/framework-benchmark/practice.yaml"),
                    "grading": str(
                        ROOT / "tests/fixtures/grading/framework-benchmark/practice.yaml"
                    ),
                    "execution": {"mode": "live-benchmark", "wall_time_seconds": 20},
                    "systems": ["crewai"],
                    "system_profiles": {
                        "crewai": {
                            "adapter": "crewai",
                            "version": "1.15.51",
                            "python": python,
                            "role_prompt": "Complete the task with the provided inputs and tools.",
                        }
                    },
                    "limits": {"real_model_requests": None, "experiment_total_tokens": None},
                    "model_profile": {
                        "model": "fixture-model",
                        "base_url": f"http://127.0.0.1:{gateway.server_port}/v1",
                        "api_key_env": "TESTBED_CREWAI_API_KEY",
                    },
                }
            )
        )
        cli = CliRunner()
        denied = cli.invoke(app, ["run", str(profile), "--output", str(tmp_path)])
        assert denied.exit_code == 2 and not calls
        run = cli.invoke(app, ["run", str(profile), "--output", str(tmp_path), "--allow-model"])
        assert run.exit_code == 0, run.output
        result = json.loads(run.output)
        row = json.loads(Path(result["report"]).with_suffix(".json").read_text())["rows"][0]
        assert row["verdict"] == "passed", row
        assert row["usage_source"] == "framework"
        assert row["observed_model_requests"] == len(calls) == 6
        events = json.loads((Path(result["experiment"]) / row["tool_events"]).read_text())
        assert [e["result"] for e in events if e["target"] == "practice-b.csv"] == [
            "temporarily unavailable",
            "read",
        ]
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join()
