"""Optional no-model lifecycle probe against a locally built, pinned BB server."""

import os
import secrets
import socket
import subprocess
import time
from pathlib import Path

import pytest
from pydantic import SecretStr

from agent_testbed.bb import BBClient, BBHttpAdapter, BBTransportUncertain
from agent_testbed.bb_benchmark import benchmark_goal
from agent_testbed.bb_contracts import BB_SOURCE_COMMIT
from agent_testbed.config import load_experiment

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.enable_socket
def test_pinned_bb_confirms_and_cancels_a_public_draft(tmp_path: Path) -> None:
    binary = os.environ.get("TESTBED_BB_BINARY")
    if not binary:
        pytest.skip("Set TESTBED_BB_BINARY to a local c477e90 BB build")
    with socket.socket() as port_probe:
        port_probe.bind(("127.0.0.1", 0))
        port = port_probe.getsockname()[1]
    credential = secrets.token_urlsafe(32)
    data = tmp_path / "bb-data"
    data.mkdir()
    env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "DATA_ROOT": str(data),
        "HTTP_ROOT": str(tmp_path),
        "HTTP_LISTEN": f"127.0.0.1:{port}",
        "BB_OPERATOR_TOKEN": credential,
        "BB_PRICING_PROVIDER": "none",
        "BB_INFRA_ENABLED": "false",
        "BB_COMMANDER_SESSION": "false",
    }
    log = tmp_path / "bb.log"
    with log.open("wb") as stdout:
        server = subprocess.Popen(
            [str(Path(binary).absolute()), "serve"],
            cwd=tmp_path,
            env=env,
            stdout=stdout,
            stderr=subprocess.STDOUT,
        )
    client = BBClient(f"http://127.0.0.1:{port}/", SecretStr(credential), timeout=1)
    try:
        adapter = BBHttpAdapter(client)
        ready_by = time.time() + 8
        while True:
            try:
                adapter.verify_version(BB_SOURCE_COMMIT[:7])
                break
            except BBTransportUncertain:
                if server.poll() is not None or time.time() >= ready_by:
                    raise AssertionError(log.read_text()) from None
                time.sleep(0.05)
        task = load_experiment(ROOT / "experiments/smoke-benchmark.yaml").tasks[0].spec
        journal = tmp_path / "intent"
        handle = adapter.create_draft("run-probe", "concerto", task.instruction, journal)
        observed = adapter.poll(handle)
        assert observed.lifecycle.status == "draft"
        adapter.start_draft(handle, benchmark_goal(task), journal, time.time() + 5)
        assert adapter.draft_snapshot(handle)["confirmed_version"] > 0
        adapter.start_draft(handle, benchmark_goal(task), journal, time.time() + 5)
        assert adapter.cancel(handle, "local integration probe completed")["request_accepted"]
        assert adapter.poll(handle).lifecycle.status == "cancelled"
        assert adapter.cleanup(handle)["cleanup_status"] == "unknown"
    finally:
        client.close()
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
