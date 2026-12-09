"""Opt-in real user/PID/network namespace checks; no Docker daemon is changed."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_testbed.controller import experiment_status, run_experiment
from agent_testbed.io import TestbedError, read_json
from agent_testbed.reports import report_experiment
from agent_testbed.sandbox import bubblewrap_command

REAL_PROBE = pytest.mark.skipif(
    os.environ.get("TESTBED_BWRAP_PROBE") != "1", reason="bubblewrap probe is opt-in"
)


def staged_attempt(tmp_path: Path) -> Path:
    attempt = tmp_path / "public" / "attempt"
    (attempt / "work" / "inputs").mkdir(parents=True)
    (attempt / "request.json").write_text("{}\n")
    (attempt / "work" / "inputs" / "input.txt").write_text("public\n")
    return attempt


def test_missing_bwrap_fails_without_host_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(TestbedError, match="bubblewrap requires"):
        bubblewrap_command([sys.executable, "-c", "raise Exception('host ran')"], tmp_path, {})


def test_sandbox_startup_failure_is_infra_error_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_command(command, attempt, environment):
        return [sys.executable, "-c", "raise SystemExit(3)"], environment

    monkeypatch.setattr("agent_testbed.controller.bubblewrap_command", fail_command)
    config = Path(__file__).resolve().parents[1] / "experiments/smoke-bwrap.yaml"
    root = run_experiment(config, tmp_path, score=False)
    status = experiment_status(root)
    assert status["recorded_runs"] == 4
    assert all(r["terminal_reason"] == "infra_error" for r in status["runs"])
    assert not list(root.glob("runs/*/attempts/*/inspect/*.eval"))
    assert status["unconfirmed_resources"] == []


@pytest.mark.requires_bwrap
@REAL_PROBE
def test_namespaces_hide_grading_canary_host_env_and_symlink(tmp_path: Path) -> None:
    attempt = staged_attempt(tmp_path)
    private = tmp_path / "private-grading-canary.txt"
    private.write_text("PRIVATE_TEST_CANARY_NOT_BUSINESS_DATA")
    (attempt / "work" / "leak").symlink_to(private)
    script = """
import json, os, pathlib, socket
private = pathlib.Path(__import__('sys').argv[1])
work = pathlib.Path.cwd()
checks = {
 'host_canary_hidden': not private.exists(),
 'symlink_escape_blocked': not (work / 'leak').exists(),
 'host_passwords_hidden': not pathlib.Path('/etc/passwd').exists(),
 'env_clean': 'TESTBED_PRIVATE_CANARY' not in os.environ,
 'docker_socket_hidden': not pathlib.Path('/var/run/docker.sock').exists(),
 'net_namespace': os.readlink('/proc/self/ns/net'),
 'pid_namespace': os.readlink('/proc/self/ns/pid'),
 'host_pid_hidden': not pathlib.Path('/proc/' + __import__('sys').argv[2]).exists(),
}
for name, path in [('input_readonly',work/'inputs/input.txt'),
                   ('request_readonly',work.parent/'request.json'),
                   ('source_readonly',pathlib.Path('/app/agent_testbed/.testbed-must-not-create'))]:
 try:
  path.write_text('must-not-write')
  checks[name] = False
 except OSError:
  checks[name] = True
try:
 socket.create_connection(('1.1.1.1',53),timeout=0.2)
 checks['network_blocked'] = False
except OSError:
 checks['network_blocked'] = True
(work / 'artifact.txt').write_text('saved-before-teardown')
print(json.dumps(checks))
"""
    command, env = bubblewrap_command(
        [sys.executable, "-c", script, str(private), str(os.getpid())],
        attempt,
        {"HOME": str(attempt / "work"), "PATH": os.defpath},
    )
    # A canary in the parent environment must not enter the sandbox.
    env["TESTBED_PRIVATE_CANARY"] = "LOCAL_SECRET_CANARY"
    completed = subprocess.run(command, env=env, capture_output=True, timeout=20)
    assert completed.returncode == 0, completed.stderr.decode()
    checks = json.loads(completed.stdout)
    assert checks.pop("net_namespace") != os.readlink("/proc/self/ns/net")
    assert checks.pop("pid_namespace") != os.readlink("/proc/self/ns/pid")
    assert all(checks.values()), checks
    assert (attempt / "work" / "artifact.txt").read_text() == "saved-before-teardown"
    assert private.read_text() == "PRIVATE_TEST_CANARY_NOT_BUSINESS_DATA"


@pytest.mark.requires_bwrap
@REAL_PROBE
def test_inspect_runs_and_exports_after_namespace_teardown(tmp_path: Path) -> None:
    config = Path(__file__).resolve().parents[1] / "experiments/smoke-bwrap.yaml"
    root = run_experiment(config, tmp_path)
    summary = read_json(report_experiment(root) / "summary.json")
    assert summary["score_counts"] == {"passed": 2, "failed": 2}
    assert all(r["real_model_requests"] == 0 for r in summary["rows"])
    assert experiment_status(root)["unconfirmed_resources"] == []
    assert read_json(root / "environment.json")["sandbox"] == "bubblewrap"
    for row in summary["rows"]:
        snapshot = root / row["snapshot"]
        assert read_json(snapshot)["artifacts"]


@pytest.mark.requires_bwrap
@REAL_PROBE
def test_cancel_namespace_worker_confirms_no_remaining_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_interruption import running_controller

    from agent_testbed.controller import cancel_experiment

    config = Path(__file__).resolve().parents[1] / "experiments/smoke-bwrap.yaml"
    with running_controller(config, tmp_path) as (process, root, store):
        cancel_experiment(root)
        process.wait(timeout=15)
        assert process.returncode == 0
        assert experiment_status(root)["state"] == "cancelled"
        assert experiment_status(root)["unconfirmed_resources"] == []
