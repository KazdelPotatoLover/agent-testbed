"""BB API-shaped fixtures from reviewed source; no actual BB or model calls."""

import json

import httpx
import pytest
from pydantic import SecretStr

from agent_testbed.bb import BBClient, BBError, BBHttpAdapter, BBTransportUncertain
from agent_testbed.bb_contracts import BB_SOURCE_COMMIT, BBHandle

TOKEN = "synthetic-operator-credential-for-tests-only"
PAYLOAD = b'{"answer":42}\n'
BOARD = "BB-9001"


def reply(data, *, status=200, headers=None):
    return httpx.Response(status, json={"err": None, "msg": "OK", "data": data}, headers=headers)


class FakeBB:
    def __init__(self):
        self.requests = []
        self.lifecycle = {"status": "running", "version": 3}
        self.active = 1
        self.mode = "commander"
        self.commander = "processing"
        self.version = BB_SOURCE_COMMIT[:7]

    def __call__(self, request):
        self.requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        path = request.url.path
        if path == "/bb/api/version":
            return reply({"version": self.version})
        if path == "/bb/api/boards" and request.method == "POST":
            data = json.loads(request.content)
            assert data["guided"] is True
            assert "task_models" not in data
            return reply({"id": BOARD})
        prefix = f"/bb/b/{BOARD}/api/"
        assert path.startswith(prefix), path
        suffix = path[len(prefix) :]
        if suffix == "coordination":
            return reply({"mode": self.mode, "commander_session": self.mode == "commander"})
        if suffix == "project/status":
            if request.method == "POST":
                body = json.loads(request.content)
                assert body["version"] == self.lifecycle["version"]
                assert "actor" not in body
                self.lifecycle = {"status": body["status"], "version": body["version"] + 1}
            return reply(self.lifecycle)
        if suffix == "activity":
            return reply(
                {
                    "running": self.active,
                    "queued": 0,
                    "active_agents": self.active,
                    "commander_status": self.commander,
                    "tasks": [],
                }
            )
        raise AssertionError(path)


@pytest.fixture
def bb():
    fake = FakeBB()
    client = BBClient(
        "https://bb.example/bb/", SecretStr(TOKEN), transport=httpx.MockTransport(fake)
    )
    yield BBHttpAdapter(client), fake
    client.close()


def attach(adapter, fake):
    return adapter.attach_existing(
        "run-test", BOARD, fake.mode, expected_build_version=BB_SOURCE_COMMIT[:7]
    )


def test_modes_use_same_adapter_and_version_is_verified(bb):
    adapter, fake = bb
    for mode in ("commander", "concerto"):
        fake.mode = mode
        handle = attach(adapter, fake)
        assert handle.mode == mode
        assert adapter.poll(handle).execution_state == "running"
    assert not adapter.capabilities().model_admission_control
    assert not adapter.capabilities().live_service_verified
    fake.version = "different-build"
    with pytest.raises(BBError, match="version"):
        attach(adapter, fake)


def test_poll_does_not_equate_success_with_external_score_or_stop(bb):
    adapter, fake = bb
    handle = attach(adapter, fake)
    fake.lifecycle["status"] = "succeeded"
    observed = adapter.poll(handle)
    assert observed.self_reported_success is True
    assert observed.execution_state == "running"
    assert not observed.observed_quiescent
    assert not observed.termination_confirmed
    fake.active, fake.commander = 0, "idle"
    assert adapter.poll(handle).observed_quiescent
    assert adapter.cleanup(handle)["cleanup_status"] == "unknown"


@pytest.mark.parametrize("state", ["waiting_user", "blocked", "paused"])
def test_waiting_and_pause_map_to_blocked_without_human_assistance(bb, state):
    adapter, fake = bb
    fake.lifecycle["status"] = state
    assert adapter.poll(attach(adapter, fake)).execution_state == "blocked"
    assert not any(r.method == "POST" for r in fake.requests)


def test_versioned_cancel_is_a_request_not_termination(bb):
    adapter, fake = bb
    handle = attach(adapter, fake)
    ack = adapter.cancel(handle, "budget stop")
    assert ack["request_accepted"] and not ack["termination_confirmed"]
    assert fake.lifecycle == {"status": "cancelled", "version": 4}
    assert adapter.poll(handle).execution_state == "cancel_requested"
    assert adapter.cleanup(handle)["cleanup_status"] == "unknown"
    posts = sum(r.method == "POST" for r in fake.requests)
    assert adapter.cancel(handle, "again")["already_terminal"]
    assert posts == sum(r.method == "POST" for r in fake.requests)


def test_create_intent_and_handle_are_durable_and_no_duplicate_post(bb, tmp_path):
    adapter, fake = bb
    handle = adapter.create_draft("run-test", "commander", "public task", tmp_path)
    assert handle.board_id == BOARD
    assert adapter.create_draft("run-test", "commander", "public task", tmp_path) == handle
    assert sum(r.method == "POST" for r in fake.requests) == 1
    assert fake.requests[-1].url.path == "/bb/api/boards"
    with pytest.raises(BBError, match="differs"):
        adapter.create_draft("run-test", "concerto", "public task", tmp_path)
    assert sum(r.method == "POST" for r in fake.requests) == 1


def test_creation_response_lost_blocks_resend_after_restart(tmp_path):
    requests = []

    def lose_response(request):
        if request.url.path == "/api/version":
            return reply({"version": BB_SOURCE_COMMIT[:7]})
        requests.append(request)
        raise httpx.ReadTimeout("private server text " + TOKEN, request=request)

    for _ in range(2):
        client = BBClient(
            "https://bb.example", SecretStr(TOKEN), transport=httpx.MockTransport(lose_response)
        )
        with pytest.raises(BBTransportUncertain) as caught:
            BBHttpAdapter(client).create_draft("run-1", "commander", "public", tmp_path)
        assert TOKEN not in str(caught.value)
        client.close()
    assert len(requests) == 1
    assert len(list(tmp_path.glob("*.intent.json"))) == 1
    assert not list(tmp_path.glob("*.handle.json"))


@pytest.mark.parametrize("status", [301, 302, 307, 401, 403, 409, 429, 500, 503])
def test_failures_never_retry_redirect_or_expose_body(status):
    requests = []

    def reject(request):
        requests.append(request)
        return httpx.Response(
            status, content=TOKEN.encode(), headers={"Location": "https://foreign.example/steal"}
        )

    client = BBClient("https://bb.example", SecretStr(TOKEN), transport=httpx.MockTransport(reject))
    with pytest.raises(BBError) as caught:
        client.data("POST", "api/boards", body={})
    assert TOKEN not in str(caught.value)
    assert len(requests) == 1
    client.close()


@pytest.mark.parametrize(
    "url",
    [
        "http://foreign.example",
        "https://user:pass@bb.example",
        "https://bb.example/?token=x",
        "file:///tmp/bb",
    ],
)
def test_base_url_rejects_credentials_and_unprotected_remote_http(url):
    with pytest.raises(BBError):
        BBClient(url, SecretStr(TOKEN))


def test_cross_origin_handle_cannot_target_another_server(bb):
    adapter, _ = bb
    other = BBHandle(
        origin="https://foreign.example/", run_id="x", board_id=BOARD, mode="commander"
    )
    with pytest.raises(BBError, match="another origin"):
        adapter.poll(other)


@pytest.mark.parametrize(
    "payload",
    [b"not-json", b"{}", b'{"err":null,"msg":"OK"}', b'{"err":"denied","msg":"OK","data":{}}'],
)
def test_invalid_success_envelope_is_not_accepted(payload):
    client = BBClient(
        "https://bb.example",
        SecretStr(TOKEN),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=payload)),
    )
    with pytest.raises(BBError):
        client.data("GET", "api/version")
    client.close()
