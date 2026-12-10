"""A per-attempt BB server and task tool relay owned by the gated worker."""

import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Any, Literal

from pydantic import SecretStr

from agent_testbed.bb import BBClient, BBError, BBHttpAdapter, BBTransportUncertain
from agent_testbed.bb_benchmark import benchmark_goal
from agent_testbed.bb_contracts import BBHandle, BBObservation
from agent_testbed.bb_evidence import BBTimeline, observe_agent_api
from agent_testbed.benchmark_tasks import open_tools
from agent_testbed.contracts import Usage, WorkerOutcome, WorkerRequest
from agent_testbed.io import TestbedError, read_json, write_json_new
from agent_testbed.processes import live_identities, process_tree_identities, stop_identities
from agent_testbed.task_tools import (
    MAX_SUBMISSION_BYTES,
    SUBMISSION_DESCRIPTION,
    TaskToolError,
    TaskTools,
    submission_files_schema,
)

STOP_GRACE_SECONDS = 16
MODEL_PROVIDER = "testbed"
EXTENSION_HOOK = "export default function (rawPi: ExtensionAPI) {"
TOOL_REGISTRATION = """
  const testbedTool = async (name, params) => {
    const response = await fetch(TESTBED_ORIGIN + "/tools/" + name, {
      method: "POST",
      headers: {"Content-Type": "application/json", "Authorization": "Bearer " + TESTBED_TOKEN},
      body: JSON.stringify(params)
    });
    const body = await response.json();
    return { content: [{ type: "text", text: String(body.result) }], details: {} };
  };
  rawPi.registerTool({
    name: "read_input", label: "Read benchmark material",
    description: "Read a named UTF-8 benchmark input",
    parameters: Type.Object({ path: Type.String() }),
    execute: (_id, params) => testbedTool("read_input", params),
  });
  rawPi.registerTool({
    name: "submit_artifacts", label: "Submit benchmark deliverables",
    description: TESTBED_SUBMISSION_DESCRIPTION,
    parameters: Type.Object({ files: Type.Unsafe(TESTBED_SUBMISSION_SCHEMA) }),
    execute: (_id, params) => testbedTool("submit_artifacts", params),
  });
"""


def _tool_http(tools: TaskTools, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            self.connection.settimeout(5)
            if not secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {token}"):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_SUBMISSION_BYTES:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                if self.path == "/tools/read_input" and isinstance(data["path"], str):
                    result = tools.read_input(data["path"])
                elif self.path == "/tools/submit_artifacts" and isinstance(data["files"], dict):
                    files = data["files"]
                    if not all(
                        isinstance(key, str) and isinstance(value, str)
                        for key, value in files.items()
                    ):
                        raise ValueError
                    tools.submit_artifacts(files)
                    result = "Submission accepted"
                else:
                    raise ValueError
            except TaskToolError as exc:
                result = str(exc)
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            content = json.dumps({"result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    return Handler


def _start_environment(
    request: WorkerRequest, root: Path, relay: str, tool_token: str
) -> tuple[str, dict[str, str]]:
    assert request.system and request.system.local_bb and request.model_profile
    config = request.system.local_bb
    home = root / "home"
    package_path = home / ".local" / "node_modules"
    shutil.copytree(Path(config.pi_install) / "node_modules", package_path, symlinks=True)
    extension = Path(config.extension).read_text()
    if extension.count(EXTENSION_HOOK) != 1:
        raise TestbedError("BB extension entry point does not match the inspected mainline")
    schema = submission_files_schema([output.path for output in request.task.outputs])
    injected = (
        TOOL_REGISTRATION.replace("TESTBED_ORIGIN", json.dumps(relay))
        .replace("TESTBED_TOKEN", json.dumps(tool_token))
        .replace("TESTBED_SUBMISSION_DESCRIPTION", json.dumps(SUBMISSION_DESCRIPTION))
        .replace("TESTBED_SUBMISSION_SCHEMA", f"JSON.parse({json.dumps(json.dumps(schema))})")
    )
    extension_path = root / "bb-extension.ts"
    extension_path.write_text(extension.replace(EXTENSION_HOOK, EXTENSION_HOOK + injected))
    model = request.model_profile
    pi_home = root / "pi-config"
    write_json_new(
        pi_home / "models.json",
        {
            "providers": {
                MODEL_PROVIDER: {
                    "api": "openai-completions",
                    "baseUrl": model.base_url,
                    "apiKey": os.environ["TESTBED_ACTIVE_MODEL_KEY"],
                    "models": [
                        {
                            "id": model.model,
                            "reasoning": False,
                            "input": ["text"],
                            "contextWindow": 100000,
                            "maxTokens": 4096,
                            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        }
                    ],
                }
            }
        },
    )
    write_json_new(pi_home / "settings.json", {"retry": {"enabled": False}})
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{reservation.getsockname()[1]}"
    return f"http://{address}/", {
        "PATH": os.defpath,
        "HOME": str(home),
        "DATA_ROOT": str(root / "data"),
        "HTTP_ROOT": str(root),
        "HTTP_LISTEN": address,
        "BB_OPERATOR_TOKEN": secrets.token_urlsafe(32),
        "BB_PRICING_PROVIDER": "none",
        "BB_INFRA_ENABLED": "false",
        "BB_COMMANDER_SESSION": "false",
        "BB_GATEWAY_ENABLED": "false",
        "BB_PI_AGENT_AUTOSTART": "false",
        "BB_EXECUTION_PLANE": "local",
        "BB_SANDBOX_ENGINE": "bwrap",
        "BB_SANDBOX_DOCKER_SOCK": "off",
        "DOCKER_HOST": f"unix://{root}/unused.sock",
        "BB_PI_HOME": str(pi_home),
        "PI_BIN": str(package_path / ".bin" / "pi"),
        "BB_EXTENSION": str(extension_path),
        "BB_TASK_MODELS": f"{MODEL_PROVIDER}/{model.model}",
        "BB_MAX_AGENTS": "2",
        "BB_TASK_RETRY": "0",
        "BB_CONCLUDE_GRACE": "2s",
        "BB_CONFIRMATIONS_NEEDED": "2",
        "BB_TASK_TIMEOUT": f"{request.wall_time_seconds + STOP_GRACE_SECONDS}s",
    }


def _workspace_rows(database: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=1) as conn:
        conn.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in conn.execute(
                "SELECT task_id,engine,status,pid FROM workspaces ORDER BY created_at"
            )
        ]


def _usage(adapter: BBHttpAdapter, handle: BBHandle) -> Usage:
    try:
        usage = adapter.usage(handle)
        calls = adapter.calls(handle)
    except TestbedError:
        usage, calls = {}, None
    return Usage(
        source="framework",
        complete=False,
        model_cost=None,
        real_model_requests=None,
        observed_model_requests=len(calls) if calls is not None else None,
        input_tokens=usage.get("input_tokens_total"),
        output_tokens=usage.get("output_tokens_total"),
    )


def _drive_board(
    request: WorkerRequest,
    attempt: Path,
    tools: TaskTools,
    adapter: BBHttpAdapter,
    client: BBClient,
    database_root: Path,
    handle: BBHandle,
    timeline: BBTimeline,
) -> WorkerOutcome:
    assert request.deadline is not None
    journal = attempt / "bb"
    write_json_new(attempt / "bb-handle.json", handle.model_dump())
    patch = benchmark_goal(request.task)
    input_names = ", ".join(asset.path for asset in request.task.inputs)
    patch["goal"] = (
        f"Use the read_input tool with the exact input paths: {input_names}. "
        "The tool returns their contents directly. Submit the artifacts with submit_artifacts. "
        "Its files argument is an object mapping each required filename to its full text. "
        "If a tool reports temporarily unavailable, retry the operation. Continue through BB's "
        "native review and delivery once you have a submission receipt.\n\n"
        + request.task.instruction
    )
    if request.system and request.system.local_bb and request.system.local_bb.delivery_handoff:
        patch["goal"] += (
            "\n\nDelivery ownership: the independent verifier whose confirmation completes "
            "the required acceptance ledger owns final delivery. The author publishes the "
            "required files as evidence and leaves delivery to that verifier. The verifier must "
            "confirm independently, then check GET /api/agent/acceptance for complete=true. "
            "As soon as complete, package the accepted evidence files and a root deliverables.json "
            "mapping every contract deliverable to its file and role. Publish that directory with "
            "bb_publish, then POST /api/agent/delivery with the returned snapshot artifact_id. "
            "If the delivery request is rejected or the state is failed, read the error, repair "
            "the package, and resubmit while the same acceptance ledger is current. Check "
            "GET /api/agent/delivery for state.status=passed before ending your task."
        )
    patch.update(
        {"max_agents": 2, "concurrency_selected": True, "mode": "concerto", "mode_selected": True}
    )
    stop_path = attempt / "stop-request.json"
    database = database_root / "boards" / handle.board_id / "sqlite.db"
    if not stop_path.exists() and time.time() < request.deadline:
        adapter.start_draft(handle, patch, journal, request.deadline)

    terminal: BBObservation | None = None
    reason: Literal["finished", "agent_error", "infra_error", "timed_out"] = "infra_error"
    execution_ended = request.deadline
    stop_reason = None
    before_stop: BBObservation | None = None
    drain_until = None
    known_workers: dict[int, int] = {}
    cleanup: Literal["confirmed", "unknown"] = "unknown"
    forced_cleanup = False
    sample_at = 0.0
    goal_closed_at = None
    while True:
        observed = adapter.poll(handle)
        if observed.lifecycle.status == "succeeded" and goal_closed_at is None:
            try:
                goal_closed_at = client.board_data(handle.board_id, "goal")["goal"]["updated_at"]
            except (BBError, KeyError, TypeError):
                pass
        timeline.record(
            "project",
            changes_only=True,
            status=observed.lifecycle.status,
            goal_closed_at=goal_closed_at,
            version=observed.lifecycle.version,
        )
        if time.monotonic() >= sample_at:
            timeline.sample(client, handle.board_id)
            sample_at = time.monotonic() + 0.5
        rows = _workspace_rows(database)
        running_pids = {
            row["pid"]
            for row in rows
            if row["pid"] and row["status"] in {"creating", "ready", "running", "finishing"}
        }
        roots = running_pids | set(live_identities(known_workers))
        for pid, start in process_tree_identities(roots, known_workers).items():
            known_workers.setdefault(pid, start)
        clock = time.time()
        if drain_until is None:
            terminal = observed
            if stop_path.exists() or clock >= request.deadline:
                stop_reason = read_json(stop_path)["reason"] if stop_path.exists() else "timed_out"
                before_stop = observed
                reason = "timed_out" if stop_reason == "timed_out" else "infra_error"
                execution_ended = min(clock, request.deadline)
                tools.close()
                adapter.cancel(handle, stop_reason)
                drain_until = time.monotonic() + STOP_GRACE_SECONDS
            elif observed.lifecycle.status in {"succeeded", "failed", "cancelled"}:
                reason = "finished" if observed.lifecycle.status == "succeeded" else "agent_error"
                execution_ended = clock
                tools.close()
                drain_until = time.monotonic() + STOP_GRACE_SECONDS
        else:
            terminal = observed
            native_idle = (
                observed.observed_quiescent
                and observed.lifecycle.status in {"succeeded", "failed", "cancelled"}
                and all(
                    row["status"] not in {"creating", "ready", "running", "finishing"}
                    for row in rows
                )
            )
            if native_idle and not live_identities(known_workers):
                cleanup = "confirmed"
                break
            if time.monotonic() >= drain_until:
                if native_idle:
                    forced_cleanup = True
                    if stop_identities(known_workers):
                        cleanup = "confirmed"
                break
        time.sleep(0.08)

    assert terminal is not None
    timeline.sample(client, handle.board_id)
    cleanup_seconds = max(0.0, time.time() - execution_ended)
    write_json_new(
        attempt / "framework-log.json",
        {
            "framework": "bb",
            "handle": handle.model_dump(),
            "project": terminal.model_dump(),
            "activity_at_stop": before_stop.model_dump() if before_stop else None,
            "stop_reason": stop_reason,
            "workspaces": rows,
            "worker_pids_checked": sorted(known_workers),
            "forced_cleanup": forced_cleanup,
            "execution_ended_at_epoch": execution_ended,
            "cleanup_seconds": cleanup_seconds,
            "cleanup_scope": "local BB task process trees and project activity",
        },
    )
    return WorkerOutcome(
        run_id=request.run.run_id,
        attempt_id=request.attempt_id,
        execution_status=reason,
        inspect_log=None,
        self_reported_success=terminal.lifecycle.status == "succeeded",
        usage=_usage(adapter, handle),
        finished_at_epoch=execution_ended,
        cleanup_status=cleanup,
        cleanup_seconds=cleanup_seconds,
    )


def execute_local_bb(request: WorkerRequest, attempt: Path) -> WorkerOutcome:
    assert request.system and request.system.local_bb and request.model_profile
    assert request.deadline is not None
    if not shutil.which("bwrap"):
        raise TestbedError("Managed BB requires bubblewrap")
    tool_token = secrets.token_urlsafe(32)
    tools = open_tools(request, attempt)
    timeline = BBTimeline(attempt / "bb-events.jsonl")
    with ThreadingHTTPServer(("127.0.0.1", 0), _tool_http(tools, tool_token)) as relay:
        thread = Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            # BB bind-mounts /tmp inside workers. Keep its private runtime outside that mount.
            with ExitStack() as resources:
                root = Path(
                    resources.enter_context(
                        TemporaryDirectory(prefix="testbed-bb-", dir="/var/tmp")
                    )
                )
                origin, env = _start_environment(
                    request, root, f"http://127.0.0.1:{relay.server_port}", tool_token
                )
                env["BB_SERVER_URL"] = resources.enter_context(observe_agent_api(origin, timeline))
                binary = request.system.local_bb.binary
                with (attempt / "bb-server.log").open("wb") as log:
                    process = subprocess.Popen(
                        [binary, "serve"],
                        cwd=root,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                client = BBClient(origin, SecretStr(env["BB_OPERATOR_TOKEN"]), timeout=2)
                try:
                    adapter = BBHttpAdapter(client)
                    while True:
                        try:
                            adapter.verify_version(request.system.version)
                            break
                        except BBTransportUncertain:
                            if process.poll() is not None or time.time() >= request.deadline:
                                raise TestbedError(
                                    "Managed BB server did not become ready"
                                ) from None
                            time.sleep(0.08)
                    handle = adapter.create_draft(
                        request.run.run_id,
                        "concerto",
                        request.task.instruction,
                        attempt / "bb",
                        expected_build_version=request.system.version,
                        task_models=(f"{MODEL_PROVIDER}/{request.model_profile.model}",),
                    )
                    return _drive_board(
                        request, attempt, tools, adapter, client, root / "data", handle, timeline
                    )
                finally:
                    client.close()
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=3)
        finally:
            timeline.seal()
            relay.shutdown()
            thread.join(timeout=2)
