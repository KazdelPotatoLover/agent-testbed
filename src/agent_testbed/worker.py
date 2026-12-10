"""Trusted mock worker: gated start and public request; not an OS security boundary."""

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Literal

from agent_testbed.benchmark_tasks import execute_fixture, open_tools
from agent_testbed.contracts import Usage, WorkerOutcome, WorkerRequest
from agent_testbed.io import TestbedError, read_json, write_json_new
from agent_testbed.offline import offline_execution


def execute_attempt(request_path: Path) -> None:
    request = WorkerRequest.model_validate(read_json(request_path))
    attempt = request_path.parent
    if request.system:
        if request.model_profile and request.model_profile.gateway is not None:
            from agent_testbed.model_gateway import measured_worker

            with measured_worker(request, attempt) as routed_request:
                execute_benchmark_attempt(routed_request, attempt)
        else:
            execute_benchmark_attempt(request, attempt)
        return
    from agent_testbed.backend import execute_inspect

    state: Literal["finished", "agent_error", "infra_error", "timed_out"] = "infra_error"
    error = None
    inspect_log = None
    claimed = None
    usage = None
    if os.environ.get("TESTBED_WORKER_HOLD") == "1":
        write_json_new(attempt / "ready.json", {"pid": os.getpid()})
        deadline = time.monotonic() + 60
        while not (attempt / "release").exists() and time.monotonic() < deadline:
            time.sleep(0.03)
    try:
        if os.environ.get("TESTBED_WORKER_FAIL") == "1":
            state = "agent_error"
            raise RuntimeError("fixture agent failed")
        with offline_execution():
            log = execute_inspect(
                request.task,
                request.run.system_id,
                request.run.run_id,
                request.attempt_id,
                attempt / "work" / "inputs",
                attempt / "work" / "output",
                attempt / "inspect",
                request.wall_time_seconds,
            )
        if log.location:
            # Worker logs are relative to the experiment directory.
            inspect_log = str(Path(log.location).relative_to(attempt.parents[3]))
        samples = log.samples or []
        if len(samples) == 1:
            sample = samples[0]
            if sample.limit:
                state = "timed_out" if sample.limit.type == "time" else "agent_error"
                error = f"Inspect sample limit: {sample.limit.type}"
            elif sample.error:
                state, error = "agent_error", sample.error.message
            elif log.status == "success":
                state = "finished"
                value = json.loads(sample.output.completion).get("success")
                claimed = value if isinstance(value, bool) else None
            else:
                error = log.error.message if log.error else f"Inspect status: {log.status}"
            usage = Usage()
        else:
            error = log.error.message if log.error else f"Inspect status: {log.status}"
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    if os.environ.get("TESTBED_WORKER_OMIT_OUTPUT") == "1":
        shutil.rmtree(attempt / "work" / "output", ignore_errors=True)
    outcome = WorkerOutcome(
        run_id=request.run.run_id,
        attempt_id=request.attempt_id,
        execution_status=state,
        self_reported_success=claimed,
        inspect_log=inspect_log,
        usage=usage,
        error=error,
    )
    write_json_new(attempt / "worker-result.json", outcome.model_dump())


def execute_benchmark_attempt(request: WorkerRequest, attempt: Path) -> None:
    state: Literal["finished", "agent_error", "infra_error", "timed_out"] = "finished"
    error = None
    usage = None
    assert request.system is not None
    try:
        if request.system.adapter == "bb-local":
            from agent_testbed.bb_local import execute_local_bb

            outcome = execute_local_bb(request, attempt)
            write_json_new(attempt / "worker-result.json", outcome.model_dump())
            return
        tools = open_tools(request, attempt)
        if request.system.adapter == "crewai":
            from agent_testbed.crewai_runner import execute_crewai

            usage = execute_crewai(request, tools, attempt)
        elif request.system.adapter == "local-fixture":
            execute_fixture(request, tools)
            usage = Usage()
        else:
            raise TestbedError("The worker cannot execute a remote adapter")
    except (ImportError, TestbedError, OSError) as exc:
        state = "infra_error"
        error = f"Benchmark worker could not execute: {type(exc).__name__}"
    except Exception as exc:
        state = "agent_error" if request.system.adapter == "crewai" else "infra_error"
        error = f"Benchmark worker failed: {type(exc).__name__}"
    outcome = WorkerOutcome(
        run_id=request.run.run_id,
        attempt_id=request.attempt_id,
        execution_status=state,
        inspect_log=None,
        self_reported_success=state == "finished",
        usage=usage,
        error=error,
        finished_at_epoch=time.time(),
    )
    write_json_new(attempt / "worker-result.json", outcome.model_dump())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args()
    # Parent closes this pipe on death. No task is run until registration is committed.
    if sys.stdin.buffer.read(1) != b"G":
        return
    execute_attempt(args.request.resolve())


if __name__ == "__main__":
    main()
