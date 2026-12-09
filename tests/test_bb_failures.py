"""Additional protocol counterexamples for bounded and conservative remote handling."""

import hashlib
import json

import httpx
import pytest
from pydantic import SecretStr
from test_bb_contracts import BOARD, TOKEN, FakeBB, attach, reply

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


def test_inventory_changes_prevent_manifest_publication(tmp_path):
    fake = FakeBB()
    fake.lifecycle["status"] = "cancelled"
    fake.active, fake.commander = 0, "idle"
    artifact_reads = 0

    def mutate(request):
        nonlocal artifact_reads
        if request.url.path.endswith("/api/artifacts"):
            artifact_reads += 1
            if artifact_reads > 1:
                return reply([], headers={"X-Total-Count": "0"})
        return fake(request)

    client = client_for(mutate)
    adapter = BBHttpAdapter(client)
    with pytest.raises(BBError, match="inventory changed"):
        adapter.collect(attach(adapter, fake), tmp_path / "partial")
    assert (tmp_path / "partial/artifacts/artifact-1.bin").exists()
    assert not (tmp_path / "partial/manifest.json").exists()
    client.close()


def test_archive_is_preserved_without_extraction(tmp_path):
    fake = FakeBB()
    fake.lifecycle["status"] = "cancelled"
    fake.active, fake.commander = 0, "idle"
    payload = b"archive bytes are never executed or extracted"
    fake.artifact.update(
        kind="snapshot", size=len(payload), sha256=hashlib.sha256(payload).hexdigest()
    )

    def archive(request):
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=payload)
        return fake(request)

    client = client_for(archive)
    adapter = BBHttpAdapter(client)
    manifest = adapter.collect(attach(adapter, fake), tmp_path / "collected")
    data = json.loads(manifest.read_text())
    assert data["artifacts"][0]["file"].endswith(".tar.gz")
    assert data["model_calls"][0]["id"] == "call-1"
    assert data["snapshot_consistency"].startswith("observed_")
    assert len(list((manifest.parent / "artifacts").iterdir())) == 1
    client.close()


def test_json_response_has_bounded_stream_size():
    client = client_for(lambda request: httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 1)))
    with pytest.raises(BBError, match="size"):
        client.data("GET", "api/version")
    client.close()


@pytest.mark.parametrize("rows,total", [([{"id": "a"}], "2"), ([], "not-number")])
def test_pagination_does_not_silently_drop_data(rows, total):
    client = client_for(lambda request: reply(rows, headers={"X-Total-Count": total}))
    with pytest.raises(BBError, match="pagination"):
        client.pages(BOARD, "artifacts")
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
