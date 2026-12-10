"""Opt-in CLI acceptance with native BB and CrewAI against one local model fixture."""

import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_ROOT = ROOT / "suites/framework-benchmark"
GRADING_ROOT = ROOT / "tests/fixtures/grading/framework-benchmark"
FORMAL_TASKS = tuple(
    Path(item).parent.name
    for item in yaml.safe_load((BENCHMARK_ROOT / "suite.yaml").read_text())["tasks"]
)
BB_FILES = ("TESTBED_BB_MAIN_BINARY", "TESTBED_BB_MAIN_EXTENSION", "TESTBED_BB_MAIN_PI_INSTALL")


class ScriptedModel:
    def __init__(
        self,
        task_id: str = "practice-recovery",
        *,
        hold: bool = False,
        pause_entry: bool = False,
        native_delivery_owner: bool = False,
    ) -> None:
        self.hold = hold
        self.pause_entry = pause_entry
        self.native_delivery_owner = native_delivery_owner
        self.task = yaml.safe_load((BENCHMARK_ROOT / "tasks" / task_id / "task.yaml").read_text())
        self.fault = self.task.get("tool_fault", {})
        grading = "practice.yaml" if task_id == "practice-recovery" else "grading.yaml"
        rules = yaml.safe_load((GRADING_ROOT / grading).read_text())["rules"]
        expected = {
            r["output_path"]: r["expected"]["path"] for r in rules if r["task_id"] == task_id
        }
        self.files = {
            output["path"]: (GRADING_ROOT / expected[output["path"]]).read_text()
            for output in self.task["outputs"]
        }
        self.primary = next(iter(self.files))
        self.arrived = threading.Event()
        self.release = threading.Event()
        self.disconnected = threading.Event()
        self.shutdown = threading.Event()
        self.seen: list[str] = []
        self.errors: list[str] = []
        self.author_started = False
        self.artifact_id: str | None = None
        self.disconnected_at: float | None = None

    def _reads(self, paths: list[str]) -> list[tuple[str, dict[str, Any]]]:
        reads = []
        for path in paths:
            read = ("read_input", {"path": path})
            reads.append(read)
            if self.fault.get("operation") == "read_input" and self.fault["target"] == path:
                reads.append(read)
        return reads

    def _crewai(
        self, names: set[str], messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> tuple[str, tuple[str, dict[str, Any]] | None, str]:
        paths = [item["path"] for item in self.task["inputs"]]
        history = json.dumps(messages)
        if "read_input" in names:
            if self.task["scenario"] == "parallel":
                paths = [path for path in paths if f"Analyze only the input {path}." in history]
                assert len(paths) == 1, "Expected one input assigned to each analyst"
            reads = self._reads(paths)
            prepared = "Evidence prepared for " + ", ".join(paths) + "."
            if self.task["scenario"] == "handoff":
                prepared += "\n" + self.files[self.primary]
            call = reads[len(tools)] if len(tools) < len(reads) else None
            return "crew_read", call, prepared
        evidence = paths if self.task["scenario"] == "parallel" else [", ".join(paths)]
        for prepared in evidence:
            assert f"Evidence prepared for {prepared}." in history, (
                f"CrewAI delivery role did not receive upstream evidence for {prepared}"
            )
        return "crew_submit", self._submit(tools), "Task tool work completed."

    def _submit(self, tools: list[dict[str, Any]]) -> tuple[str, dict[str, Any]] | None:
        if not tools:
            return "submit_artifacts", {"files": self.files}
        if self.fault.get("operation") == "submit_artifacts" and len(tools) == 1:
            assert "temporarily unavailable" in str(tools[-1]["content"])
            return "submit_artifacts", {"files": self.files}
        assert "Submission accepted" in str(tools[-1]["content"])
        return None

    def _package(
        self, tools: list[dict[str, Any]], *, confirm: bool
    ) -> tuple[str, dict[str, Any]] | None:
        assert self.artifact_id, "BB verifier started before author evidence was published"
        prior = len(tools)
        manifest = {
            "entries": [
                {"path": path, "title": path, "role": "report", "deliverables": [path]}
                for path in self.files
            ]
        }
        steps: list[tuple[str, dict[str, Any]]] = [("bb_read_artifact", {"id": self.artifact_id})]
        if confirm:
            steps.append(("bb_confirm", self.confirmation()))
        if confirm and self.native_delivery_owner:
            steps.append(
                ("bb_finish", {"status": "completed", "summary": "Independent vote recorded."})
            )
            return steps[prior] if prior < len(steps) else None
        steps.extend(
            [
                *[
                    ("write", {"path": f"delivery/{path}", "content": content})
                    for path, content in self.files.items()
                ],
                ("write", {"path": "delivery/deliverables.json", "content": json.dumps(manifest)}),
                ("bb_publish", {"path": "delivery", "description": "Final delivery"}),
            ]
        )
        if prior == 1:
            assert self.primary in str(tools[-1]["content"]), tools[-1]["content"]
        if prior < len(steps):
            return steps[prior]
        if prior == len(steps):
            data = json.dumps({"artifact_id": self._artifact_id(tools[-1])})
            return (
                "bash",
                {
                    "command": (
                        "curl -fsS -X POST -H 'Content-Type: application/json' "
                        f"-d '{data}' \"$BB/api/agent/delivery\""
                    ),
                },
            )
        if prior == len(steps) + 1:
            return "bb_finish", {"status": "completed", "summary": "Verified the delivery."}
        return None

    @staticmethod
    def _artifact_id(message: dict[str, Any]) -> str:
        match = re.search(r"\bart-[a-zA-Z0-9_-]+", str(message["content"]))
        assert match, message["content"]
        return match.group()

    def answer(self, body: dict[str, Any]) -> tuple[str, tuple[str, dict[str, Any]] | None, str]:
        functions = {tool["function"]["name"]: tool["function"] for tool in body.get("tools", [])}
        if submission := functions.get("submit_artifacts"):
            files_schema = submission["parameters"]["properties"]["files"]
            assert set(files_schema["properties"]) == set(self.files)
            assert set(files_schema["required"]) == set(self.files)
        messages = body["messages"]
        tools = [message for message in messages if message["role"] == "tool"]
        if "bb_confirm" not in functions:
            return self._crewai(set(functions), messages, tools)

        text = "Task tool work completed."
        prior = len(tools)
        history = json.dumps(messages)
        if self.native_delivery_owner and (
            '"call_delivery_' in history
            or "You own the final delivery for this completed acceptance ledger" in history
        ):
            return "delivery", self._package(tools, confirm=False), text
        verifier = '"call_verify_' in history or (not prior and self.author_started)
        if verifier:
            return "verify", self._package(tools, confirm=True), text

        self.author_started = True
        reads = self._reads([item["path"] for item in self.task["inputs"]])
        if prior < len(reads):
            return "author", reads[prior], text
        offset = prior - len(reads)
        retries = int(self.fault.get("operation") == "submit_artifacts")
        if offset <= retries:
            return "author", self._submit(tools[len(reads) :]), text
        offset -= retries + 1
        if offset == 0:
            assert "Submission accepted" in str(tools[-1]["content"])
            return (
                "author",
                ("write", {"path": self.primary, "content": self.files[self.primary]}),
                text,
            )
        if offset == 1:
            return (
                "author",
                ("bb_publish", {"path": self.primary, "description": self.primary}),
                text,
            )
        if offset == 2:
            self.artifact_id = self._artifact_id(tools[-1])
            return "author", ("bb_confirm", self.confirmation()), text
        if offset == 3:
            return "author", ("bb_finish", {"status": "completed", "summary": "Submitted."}), text
        return "author", None, text

    def confirmation(self) -> dict[str, Any]:
        return {
            "stage_id": "stage-1",
            "payload": {},
            "evidence": [{"command": f"cat {self.primary}", "artifact_id": self.artifact_id}],
        }

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fixture = self
        request_ids = count(1)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    assert self.path == "/v1/chat/completions"
                    assert body["model"] == "fixture-model"
                    assert self.headers["Authorization"] == "Bearer native-fixture-key"
                    index = next(request_ids)
                    if fixture.hold:
                        fixture.seen.append("hold")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        self.wfile.write(b": wait for client to cancel\n\n")
                        self.wfile.flush()
                        fixture.arrived.set()
                        while not fixture.shutdown.is_set():
                            if select.select([self.connection], [], [], 0.1)[0]:
                                try:
                                    data = self.connection.recv(1, socket.MSG_PEEK)
                                except ConnectionResetError:
                                    data = b""
                                if not data:
                                    fixture.disconnected_at = time.time()
                                    fixture.disconnected.set()
                                    return
                        return
                    role, call, text = fixture.answer(body)
                    fixture.seen.append(role)
                    if fixture.pause_entry and not fixture.arrived.is_set():
                        fixture.arrived.set()
                        assert fixture.release.wait(15), "restart test did not release the model"
                    calls = []
                    if call:
                        name, args = call
                        calls.append(
                            {
                                "id": f"call_{role}_{index}",
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        )
                    usage = {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15}
                    if body.get("stream"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        deltas = [{"role": "assistant"}]
                        if calls:
                            deltas.append({"tool_calls": [{"index": 0, **calls[0]}]})
                        else:
                            deltas.append({"content": text})
                        for delta in [*deltas, {}]:
                            message = {"delta": delta, "index": 0, "finish_reason": None}
                            if delta == {}:
                                message["finish_reason"] = "tool_calls" if calls else "stop"
                            chunk = {
                                "id": f"fixture-{index}",
                                "object": "chat.completion.chunk",
                                "created": 1,
                                "model": "fixture-model",
                                "choices": [message],
                            }
                            if delta == {}:
                                chunk["usage"] = usage
                            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                    else:
                        message = {"role": "assistant", "content": None if calls else text}
                        if calls:
                            message["tool_calls"] = calls
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(
                            json.dumps(
                                {
                                    "id": f"fixture-{index}",
                                    "object": "chat.completion",
                                    "created": 1,
                                    "model": "fixture-model",
                                    "usage": usage,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "message": message,
                                            "finish_reason": "tool_calls" if calls else "stop",
                                        }
                                    ],
                                }
                            ).encode()
                        )
                except (AssertionError, ValueError, KeyError, TypeError) as exc:
                    fixture.errors.append(str(exc))
                    self.send_error(500)

        return Handler


@pytest.fixture
def native_paths():
    paths = [os.environ.get(key) for key in BB_FILES]
    crew = os.environ.get("TESTBED_CREWAI_PYTHON")
    if not all(paths) or not crew:
        pytest.skip("Set the pinned BB binary, extension, Pi install and CrewAI Python paths")
    return [str(Path(path).absolute()) for path in paths], str(Path(crew).absolute())


@pytest.fixture
def gateway():
    servers = []

    def start(model: ScriptedModel):
        server = ThreadingHTTPServer(("127.0.0.1", 0), model.handler())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((model, server, thread))
        return f"http://127.0.0.1:{server.server_port}/v1"

    yield start
    for model, server, thread in servers:
        model.release.set()
        model.shutdown.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _config(tmp_path, native_paths, base_url, systems, seconds=90, task_id=None):
    (binary, extension, install), crew = native_paths
    profiles = {
        "bb": {
            "adapter": "bb-local",
            "version": "ff5d9e4",
            "coordination": "concerto",
            "local_bb": {"binary": binary, "extension": extension, "pi_install": install},
        },
        "crewai": {
            "adapter": "crewai",
            "version": "1.15.51",
            "python": crew,
            "role_prompt": "Complete the task using the supplied tools.",
        },
    }
    suite = BENCHMARK_ROOT / "practice.yaml"
    grading = GRADING_ROOT / "practice.yaml"
    if task_id:
        task_dir = Path("tasks") / task_id
        shutil.copytree(BENCHMARK_ROOT / task_dir, tmp_path / task_dir)
        suite = tmp_path / "suite.yaml"
        suite.write_text(
            yaml.safe_dump(
                {
                    "suite_id": "framework-benchmark",
                    "revision": "1",
                    "tasks": [(task_dir / "task.yaml").as_posix()],
                }
            )
        )
        selected = yaml.safe_load((GRADING_ROOT / "grading.yaml").read_text())
        selected["rules"] = [rule for rule in selected["rules"] if rule["task_id"] == task_id]
        grading = tmp_path / "grading.yaml"
        grading.write_text(yaml.safe_dump(selected))
        for rule in selected["rules"]:
            asset = rule["expected"]["path"]
            shutil.copyfile(GRADING_ROOT / asset, tmp_path / asset)

    config = tmp_path / "native.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "name": f"native-{task_id or 'practice'}",
                "suite": str(suite),
                "grading": str(grading),
                "execution": {"mode": "live-benchmark", "wall_time_seconds": seconds},
                "systems": systems,
                "system_profiles": {name: profiles[name] for name in systems},
                "limits": {"real_model_requests": None, "experiment_total_tokens": None},
                "model_profile": {
                    "model": "fixture-model",
                    "base_url": base_url,
                    "api_key_env": "TESTBED_NATIVE_FIXTURE_KEY",
                },
            }
        )
    )
    return config


def _cli(*args):
    return [sys.executable, "-m", "agent_testbed.cli", *map(str, args)]


def _result(process):
    assert process.returncode == 0, process.stderr or process.stdout
    output = json.loads(process.stdout)
    return Path(output["experiment"]), json.loads(
        Path(output["report"]).with_suffix(".json").read_text()
    )


def _evidence(experiment, row):
    return json.loads((experiment / row["framework_log"]).read_text())


@pytest.mark.enable_socket
def test_concerto_delivers_after_independent_acceptance(
    tmp_path, native_paths, gateway, monkeypatch
):
    fixed = os.environ.get("TESTBED_BB_CLOSEOUT_BINARY")
    if not fixed:
        pytest.skip("Set the BB binary containing the native closeout workflow")
    (_, extension, install), crew = native_paths
    paths = ([str(Path(fixed).absolute()), extension, install], crew)
    model = ScriptedModel(native_delivery_owner=True)
    profile = _config(tmp_path, paths, gateway(model), ["bb"])
    monkeypatch.setenv("TESTBED_NATIVE_FIXTURE_KEY", "native-fixture-key")
    run = subprocess.run(
        _cli("run", profile, "--output", tmp_path / "out", "--allow-model"),
        capture_output=True,
        text=True,
        timeout=105,
    )
    experiment, report = _result(run)
    assert not model.errors, model.errors
    [row] = report["rows"]
    assert row["artifact_passed"] and row["native_completed"], row
    assert row["delivery_attempts"] == row["delivery_http_ok"] == 1
    assert row["delivery_validation_passed"] is True
    assert row["post_submission_closeout_seconds"] > 0
    assert {"author", "verify", "delivery"} == set(model.seen)
    events = [
        json.loads(line) for line in (experiment / row["framework_events"]).read_text().splitlines()
    ]
    poll = next(item for item in events if item["kind"] == "acceptance" and item["complete"])
    delivered = next(item for item in events if item["kind"] == "delivery_response")
    assert (
        delivered["state"]["submitted_by"].removeprefix("agent:") not in poll["stages"][0]["tasks"]
    )
    assert delivered["state"]["ledger_fingerprint"]


@pytest.mark.enable_socket
@pytest.mark.parametrize("task_id", FORMAL_TASKS)
def test_native_formal_task_pair(tmp_path, native_paths, gateway, monkeypatch, task_id):
    model = ScriptedModel(task_id)
    profile = _config(tmp_path, native_paths, gateway(model), ["bb", "crewai"], task_id=task_id)
    monkeypatch.setenv("TESTBED_NATIVE_FIXTURE_KEY", "native-fixture-key")
    run = subprocess.run(
        _cli("run", profile, "--output", tmp_path / "out", "--allow-model"),
        capture_output=True,
        text=True,
        timeout=220,
    )
    experiment, report = _result(run)
    assert not model.errors, model.errors
    assert [row["verdict"] for row in report["rows"]] == ["passed", "passed"], report["rows"]
    for row in report["rows"]:
        events = json.loads((experiment / row["tool_events"]).read_text())
        assert {event["target"] for event in events if event["result"] == "read"} == {
            item["path"] for item in model.task["inputs"]
        }
        assert sum(event["result"] == "accepted" for event in events) == 1
        rejections = [event for event in events if event["result"] == "temporarily unavailable"]
        assert len(rejections) == int(bool(model.fault))
        for event in rejections:
            assert any(
                later["operation"] == event["operation"]
                and later["target"] == event["target"]
                and later["sequence"] > event["sequence"]
                and later["result"] in {"read", "accepted"}
                for later in events
            )
    assert _evidence(experiment, report["rows"][0])["project"]["lifecycle"]["status"] == "succeeded"


@pytest.mark.enable_socket
@pytest.mark.parametrize("framework", ["bb", "crewai"])
def test_native_controller_restart_reuses_attempt_and_deadline(
    tmp_path,
    native_paths,
    gateway,
    monkeypatch,
    framework,
):
    model = ScriptedModel(pause_entry=True)
    profile = _config(tmp_path, native_paths, gateway(model), [framework])
    monkeypatch.setenv("TESTBED_NATIVE_FIXTURE_KEY", "native-fixture-key")
    process = subprocess.Popen(
        _cli("run", profile, "--output", tmp_path / "out", "--allow-model"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert model.arrived.wait(22), model.errors
        experiment = next((tmp_path / "out").glob("exp-*"))
        request_file = next(experiment.glob("runs/*/attempts/*/request.json"))
        handle_file = request_file.with_name("bb-handle.json")
        initial_handle = json.loads(handle_file.read_text()) if framework == "bb" else None
        initial_deadline = json.loads(request_file.read_text())["deadline"]
        before = json.loads(subprocess.check_output(_cli("status", experiment)))
        process.kill()
        process.communicate(timeout=4)
        model.release.set()
        resumed = subprocess.run(
            _cli("resume", experiment, "--allow-model"),
            text=True,
            capture_output=True,
            timeout=105,
        )
        experiment, report = _result(resumed)
        assert not model.errors, model.errors
        assert [row["verdict"] for row in report["rows"]] == ["passed"], report["rows"]
        after = json.loads(subprocess.check_output(_cli("status", experiment)))
        assert before["runs"][0]["current_attempt_id"] == after["runs"][0]["current_attempt_id"]
        assert list(experiment.glob("runs/*/attempts/*/request.json")) == [request_file]
        assert json.loads(request_file.read_text())["deadline"] == initial_deadline
        if framework == "bb":
            project = _evidence(experiment, report["rows"][0])
            assert project["handle"] == initial_handle
            assert project["project"]["lifecycle"]["status"] == "succeeded"
            assert len(project["workspaces"]) == 2
            assert {"author", "verify"} == set(model.seen)
        (experiment / "native-fixture-observation.json").write_text(
            json.dumps(
                {
                    "model_endpoint": "loopback scripted model",
                    "framework": framework,
                    "observed_request_roles": model.seen,
                    "attempt": before["runs"][0]["current_attempt_id"],
                    "bb_handle": initial_handle,
                    "original_deadline": initial_deadline,
                },
                indent=2,
            )
            + "\n"
        )
    finally:
        model.release.set()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=4)


@pytest.mark.enable_socket
@pytest.mark.parametrize("framework", ["bb", "crewai"])
def test_native_timeout_observes_worker_and_model_disconnect(
    tmp_path, native_paths, gateway, monkeypatch, framework
):
    model = ScriptedModel(hold=True)
    profile = _config(tmp_path, native_paths, gateway(model), [framework], seconds=13)
    monkeypatch.setenv("TESTBED_NATIVE_FIXTURE_KEY", "native-fixture-key")
    run = subprocess.run(
        _cli("run", profile, "--output", tmp_path / "out", "--allow-model"),
        capture_output=True,
        text=True,
        timeout=37,
    )
    experiment, report = _result(run)
    assert model.arrived.is_set() and model.disconnected.is_set(), model.errors
    row = report["rows"][0]
    assert (row["execution_status"], row["verdict"], row["cleanup_status"]) == (
        "timed_out",
        "failed",
        "confirmed",
    )
    assert row["elapsed_seconds"] == pytest.approx(13, abs=0.1)
    assert row["cleanup_seconds"] > 0
    assert model.disconnected_at is not None
    request = next(experiment.glob("runs/*/attempts/*/request.json"))
    deadline = json.loads(request.read_text())["deadline"]
    assert model.disconnected_at >= deadline
    if framework == "bb":
        evidence = _evidence(experiment, row)
        assert evidence["activity_at_stop"]["lifecycle"]["status"] == "running"
        assert evidence["project"]["lifecycle"]["status"] == "cancelled"
        assert evidence["worker_pids_checked"]
    (experiment / "native-fixture-observation.json").write_text(
        json.dumps(
            {
                "framework": framework,
                "deadline": deadline,
                "model_client_disconnected_at": model.disconnected_at,
                "seconds_from_deadline_to_disconnect": model.disconnected_at - deadline,
            },
            indent=2,
        )
        + "\n"
    )
