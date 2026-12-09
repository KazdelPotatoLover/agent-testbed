"""Exercise the remote lifecycle against a durable, source-shaped HTTP fixture."""

import json
import os
import time
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import SecretStr

from agent_testbed.bb import BBClient, BBHttpAdapter, BBTransportUncertain
from agent_testbed.bb_contracts import BB_SOURCE_COMMIT, BBHandle
from agent_testbed.benchmark_tasks import execute_fixture, fixture_delivery, open_tools
from agent_testbed.contracts import TaskSpec, Usage, WorkerOutcome, WorkerRequest
from agent_testbed.io import ensure_json, read_json, write_json_replace
from agent_testbed.state import StateStore
from agent_testbed.task_tools import TaskToolError

FIXTURE_BOARD = "BB-1"


class BBFixture:
    def __init__(self, request: WorkerRequest, attempt: Path) -> None:
        self.request = request
        self.attempt = attempt
        self.state_path = attempt / "bb-fixture.json"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        state = read_json(self.state_path) if self.state_path.exists() else None
        if path == "/api/version" and method == "GET":
            return self.reply({"version": BB_SOURCE_COMMIT[:7]})
        if path == "/api/boards" and method == "POST":
            if state is not None:
                raise AssertionError("Duplicate BB board creation")
            body = json.loads(request.content)
            state = {
                "status": "draft",
                "version": 1,
                "mode": body["coordination_mode"],
                "draft": {"version": 1, "confirmed_version": 0, "contract": {}},
            }
            write_json_replace(self.state_path, state)
            return self.reply({"id": FIXTURE_BOARD})
        prefix = f"/b/{FIXTURE_BOARD}/api/"
        if not path.startswith(prefix) or state is None:
            return httpx.Response(404)
        route = path.removeprefix(prefix)
        if route == "coordination" and method == "GET":
            return self.reply(
                {"mode": state["mode"], "commander_session": state["mode"] == "commander"}
            )
        if route.startswith("project-draft"):
            return self.draft(route, method, request, state)
        if route == "project/status":
            if method == "POST":
                body = json.loads(request.content)
                if body["version"] != state["version"]:
                    return httpx.Response(409)
                state["status"] = "cancelled"
                state["version"] += 1
                write_json_replace(self.state_path, state)
                self.deliver_late()
            return self.reply({"status": state["status"], "version": state["version"]})
        if route == "activity" and method == "GET":
            active = int(state["status"] == "running")
            return self.reply(
                {
                    "running": active,
                    "queued": 0,
                    "active_agents": active,
                    "tasks": [],
                    "commander_status": "working" if active else "idle",
                }
            )
        return httpx.Response(404)

    def draft(
        self, route: str, method: str, request: httpx.Request, state: dict[str, Any]
    ) -> httpx.Response:
        draft = state["draft"]
        if method == "GET":
            return self.reply({"draft": draft})
        body = json.loads(request.content)
        if body["version"] != draft["version"] or draft["confirmed_version"]:
            return httpx.Response(409)
        if route == "project-draft" and method == "PATCH":
            draft["version"] += 1
            draft["contract"].update(body["patch"])
        elif route == "project-draft/confirm" and method == "POST":
            if not all(
                draft["contract"].get(key)
                for key in ("goal", "deliverables", "criteria", "completion")
            ):
                return httpx.Response(400)
            draft["confirmed_version"] = draft["version"]
            state["status"] = "running"
            write_json_replace(self.state_path, state)
            tools = open_tools(self.request, self.attempt)
            if os.environ.get("TESTBED_BB_FIXTURE_LATE_SUBMIT") == "1":
                ensure_json(
                    self.attempt / "late-delivery.json", fixture_delivery(self.request, tools)
                )
            else:
                execute_fixture(self.request, tools)
                if os.environ.get("TESTBED_BB_FIXTURE_HOLD") != "1":
                    state["status"] = "succeeded"
        else:
            return httpx.Response(404)
        write_json_replace(self.state_path, state)
        if (
            route == "project-draft/confirm"
            and os.environ.get("TESTBED_BB_FIXTURE_LOSE_CONFIRM") == "1"
        ):
            raise httpx.ReadError("Synthetic lost confirmation response")
        return self.reply(draft)

    def deliver_late(self) -> None:
        late_delivery = self.attempt / "late-delivery.json"
        if late_delivery.is_file():
            try:
                open_tools(self.request, self.attempt).submit_artifacts(read_json(late_delivery))
            except TaskToolError as exc:
                if str(exc) != "deadline":
                    raise

    @staticmethod
    def reply(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"err": None, "msg": "OK", "data": payload})


def run_bb_fixture(
    store: StateStore, claim: dict[str, Any], request: WorkerRequest, attempt: Path
) -> WorkerOutcome:
    assert request.system and request.system.coordination and request.deadline is not None
    fixture = BBFixture(request, attempt)
    client = BBClient(
        "http://localhost/",
        SecretStr("offline-benchmark-fixture"),
        transport=httpx.MockTransport(fixture),
    )
    adapter = BBHttpAdapter(client)
    journal = attempt / "bb"
    try:
        stored_handle = store.remote_handle(claim)
        if stored_handle:
            handle = BBHandle.model_validate(stored_handle)
        else:
            try:
                handle = adapter.create_draft(
                    request.run.run_id,
                    request.system.coordination,
                    request.task.instruction,
                    journal,
                )
            except BBTransportUncertain:
                if not fixture.state_path.exists():
                    raise
                # The fixture owns one durable board scoped to this attempt.
                handle = adapter.attach_existing(
                    request.run.run_id,
                    FIXTURE_BOARD,
                    request.system.coordination,
                    expected_build_version=BB_SOURCE_COMMIT[:7],
                )
            store.register_remote(claim, handle.model_dump(), request.deadline)
        if not store.attempt(claim)["stop_reason"] and time.time() < request.deadline:
            adapter.start_draft(handle, benchmark_goal(request.task), journal, request.deadline)
        return _wait(adapter, handle, request, store, claim, attempt)
    finally:
        client.close()


def benchmark_goal(task: TaskSpec) -> dict[str, Any]:
    outputs = [output.path for output in task.outputs]
    return {
        "title": task.task_id,
        "goal": task.instruction,
        "deliverables": outputs,
        "criteria": [
            {
                "id": "deliver",
                "kind": "evidence",
                "text": "Submit each artifact required by the public task.",
                "inputs": [],
                "deliverables": outputs,
                "reason": "",
            }
        ],
        "completion": "The declared artifacts have been submitted for independent evaluation.",
    }


def _wait(
    adapter: BBHttpAdapter,
    handle: BBHandle,
    request: WorkerRequest,
    store: StateStore,
    claim: dict[str, Any],
    attempt: Path,
) -> WorkerOutcome:
    assert request.deadline is not None
    state: Literal["finished", "agent_error", "infra_error", "timed_out"]
    while True:
        stop = store.attempt(claim)["stop_reason"]
        if stop or time.time() >= request.deadline:
            if not stop:
                stop = store.stop(claim, "timed_out")
            open_tools(request, attempt).close()
            adapter.cancel(handle, stop)
        observation = adapter.poll(handle)
        if observation.observed_quiescent and observation.lifecycle.status in {
            "succeeded",
            "failed",
            "cancelled",
        }:
            state = (
                "timed_out"
                if stop == "timed_out"
                else "finished"
                if observation.lifecycle.status == "succeeded"
                else "agent_error"
            )
            ensure_json(
                attempt / "framework-log.json",
                {
                    "framework": "bb-http-fixture",
                    "handle": handle.model_dump(),
                    "observation": observation.model_dump(),
                    "stop_evidence": "fixture-owned lifecycle has stopped",
                },
            )
            return WorkerOutcome(
                run_id=request.run.run_id,
                attempt_id=request.attempt_id,
                execution_status=state,
                inspect_log=None,
                self_reported_success=observation.self_reported_success,
                usage=Usage(),
                finished_at_epoch=time.time(),
            )
        time.sleep(0.05)
