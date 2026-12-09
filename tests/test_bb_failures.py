"""Additional protocol counterexamples for bounded and conservative remote handling."""

import httpx
import pytest
from pydantic import SecretStr
from test_bb_contracts import TOKEN, FakeBB, attach, reply

from agent_testbed.bb import BBClient, BBError, BBHttpAdapter


def client_for(handler):
    return BBClient(
        "https://bb.example/bb", SecretStr(TOKEN), transport=httpx.MockTransport(handler)
    )


def test_unmatched_build_blocks_create_before_post(tmp_path):
    fake = FakeBB()
    fake.version = "unreviewed"
    client = client_for(fake)
    with pytest.raises(BBError, match="version"):
        BBHttpAdapter(client).create_draft("run", "commander", "public", tmp_path)
    assert not any(r.method == "POST" for r in fake.requests)
    assert not list(tmp_path.glob("*.intent.json"))
    client.close()


def test_unknown_activity_does_not_establish_quiescence():
    fake = FakeBB()
    fake.lifecycle["status"] = "succeeded"
    fake.active, fake.commander = 0, "unknown"
    client = client_for(fake)
    observation = BBHttpAdapter(client).poll(attach(BBHttpAdapter(client), fake))
    assert not observation.observed_quiescent
    assert observation.execution_state == "running"
    client.close()


def test_conflicting_cancel_is_not_retried_or_overwritten():
    fake = FakeBB()
    requests = []

    def conflict(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(409, json={"error": "changed"})
        return fake(request)

    client = client_for(conflict)
    adapter = BBHttpAdapter(client)
    with pytest.raises(BBError, match="409"):
        adapter.cancel(attach(adapter, fake), "stop")
    assert sum(r.method == "POST" for r in requests) == 1
    assert fake.lifecycle["status"] == "running"
    client.close()


def test_json_response_has_bounded_stream_size():
    client = client_for(lambda request: httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 1)))
    with pytest.raises(BBError, match="size"):
        client.data("GET", "api/version")
    client.close()


def test_untrusted_remote_fields_do_not_leak_in_validation_error():
    fake = FakeBB()

    def invalid(request):
        if request.url.path.endswith("/project/status"):
            return reply({"status": TOKEN, "version": "not-an-integer"})
        return fake(request)

    client = client_for(invalid)
    adapter = BBHttpAdapter(client)
    with pytest.raises(BBError) as caught:
        adapter.poll(attach(adapter, fake))
    assert TOKEN not in str(caught.value)
    client.close()
