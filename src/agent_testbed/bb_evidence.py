"""Attempt-local observations of managed BB traffic and native lifecycle changes."""

import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from typing import Any
from urllib.parse import urlsplit

import httpx

from agent_testbed.bb import BBClient, BBError
from agent_testbed.io import canonical

_BODY_LIMIT = 32 * 1024
_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_OBSERVED_POSTS = {
    "/api/agent/acceptance/confirm": "acceptance_response",
    "/api/agent/acceptance/final-review": "review_response",
    "/api/agent/delivery": "delivery_response",
    "/api/delivery": "delivery_response",
}


def _redact(text: str, *secrets: str) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<REDACTED>")
    text = re.sub(
        r"(?i)\b(?:bearer\s+|(?:authorization|token|api[_-]?key|password)\s*[:=]\s*)"
        r"[^\s,;\"']+",
        "<REDACTED>",
        text,
    )
    text = re.sub(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@", r"\1<REDACTED>@", text)
    text = re.sub(r"[A-Za-z0-9_+=/-]{32,}", "<REDACTED>", text)
    return " ".join(text.split())[:600]


def _delivery(state: dict[str, Any], *secrets: str) -> dict[str, Any]:
    fields = (
        "version",
        "artifact_id",
        "status",
        "submitted_at",
        "checked_at",
        "submitted_by",
        "contract_version",
        "ledger_fingerprint",
    )
    row = {key: state[key] for key in fields if key in state}
    if isinstance(state.get("error"), str):
        row["error"] = _redact(state["error"], *secrets)
    return row


def _acceptance(ledger: dict[str, Any]) -> dict[str, Any]:
    fields = ("id", "status", "required", "confirmations", "needed", "confirmed_at", "tasks")
    stages = [
        {key: stage[key] for key in fields if key in stage} for stage in ledger.get("stages", [])
    ]
    return {
        **{key: ledger[key] for key in ("complete", "confirmed", "required") if key in ledger},
        "stages": stages,
    }


class BBTimeline:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = Lock()
        self.last: dict[str, Any] = {}
        self.sealed = False

    def record(self, kind: str, *, changes_only: bool = False, **details: Any) -> None:
        with self.lock:
            if self.sealed or (changes_only and self.last.get(kind) == details):
                return
            self.last[kind] = details
            with self.path.open("ab") as stream:
                stream.write(canonical({"kind": kind, "at_epoch": time.time(), **details}) + b"\n")

    def seal(self) -> None:
        with self.lock:
            self.sealed = True

    def sample(self, client: BBClient, board_id: str) -> None:
        for resource in ("acceptance", "delivery"):
            try:
                view = client.board_data(board_id, resource)
                if resource == "acceptance":
                    self.record(resource, changes_only=True, **_acceptance(view["acceptance"]))
                else:
                    self.record(
                        resource,
                        changes_only=True,
                        declared=view["declared"],
                        reviewable=view["reviewable"],
                        state=_delivery(view["state"]),
                        blocker=_redact(view.get("blocker", "")),
                    )
            except (BBError, KeyError, TypeError):
                self.record(f"{resource}_unavailable", changes_only=True)
        if self.last.get("acceptance", {}).get("complete"):
            try:
                tasks, _ = client.data(
                    "GET", f"b/{board_id}/api/tasks", params={"role": "delivery", "limit": 20}
                )
                fields = ("id", "role", "status", "created_at", "started_at", "ended_at")
                self.record(
                    "delivery_owners",
                    changes_only=True,
                    tasks=[
                        {key: task[key] for key in fields if key in task}
                        for task in tasks
                        if task.get("origin") == "control:delivery"
                    ],
                )
            except (BBError, KeyError, TypeError):
                self.record("delivery_owners_unavailable", changes_only=True)


def _response_event(
    timeline: BBTimeline, kind: str, status: int, body: bytes, started: float, authorization: str
) -> None:
    event: dict[str, Any] = {"http_status": status, "started_at_epoch": started}
    try:
        envelope = json.loads(body)
    except (ValueError, RecursionError):
        envelope = {}
    if isinstance(envelope, dict):
        data = envelope.get("data")
        error = envelope.get("error")
        if not isinstance(error, str) and isinstance(data, dict):
            error = data.get("error")
        if isinstance(error, str):
            event["error_body"] = {"error": _redact(error, authorization)}
        if isinstance(data, dict):
            if kind == "delivery_response" and 200 <= status < 300:
                event["state"] = _delivery(data, authorization)
                validation = data.get("status")
                event["validation_passed"] = (
                    validation == "passed" if validation in ("passed", "failed") else None
                )
            ledger = data.get("stages")
            if kind == "acceptance_response" and isinstance(ledger, dict):
                event["acceptance"] = _acceptance(ledger)
            if kind == "acceptance_response" and isinstance(data.get("stage"), dict):
                stage = data["stage"]
                event["stage"] = _acceptance({"stages": [stage]})["stages"][0]
    if kind == "delivery_response" and "validation_passed" not in event:
        event["validation_passed"] = None
    timeline.record(kind, **event)


class _AgentRelay(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _body(self) -> Iterator[bytes]:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while size := int(self.rfile.readline(256).split(b";", 1)[0].strip(), 16):
                remaining = size
                while remaining:
                    part = self.rfile.read(min(remaining, 65536))
                    if not part:
                        raise ValueError("Incomplete chunk")
                    remaining -= len(part)
                    yield part
                if self.rfile.read(2) != b"\r\n":
                    raise ValueError("Invalid chunk")
            while self.rfile.readline(8192) not in (b"\r\n", b""):
                pass
            return
        remaining = int(self.headers.get("Content-Length", "0"))
        if remaining < 0:
            raise ValueError("Invalid request size")
        while remaining:
            part = self.rfile.read(min(remaining, 65536))
            if not part:
                raise ValueError("Incomplete request")
            remaining -= len(part)
            yield part

    def forward(self) -> None:
        raise NotImplementedError

    def do_GET(self) -> None:
        self.forward()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_GET


@contextmanager
def observe_agent_api(origin: str, timeline: BBTimeline) -> Iterator[str]:
    with httpx.Client(timeout=60, follow_redirects=False, trust_env=False) as upstream:

        class Relay(_AgentRelay):
            def forward(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.scheme or parsed.netloc or not parsed.path.startswith("/api/"):
                    self.send_error(404)
                    return
                kind = _OBSERVED_POSTS.get(parsed.path) if self.command == "POST" else None
                headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in _HOP_HEADERS | {"host", "accept-encoding", "expect"}
                }
                headers["accept-encoding"] = "identity"
                content = (
                    self._body()
                    if (self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"))
                    else None
                )
                started = time.time()
                if kind == "delivery_response":
                    timeline.record("delivery_request", started_at_epoch=started)
                sent = False
                try:
                    with upstream.stream(
                        self.command,
                        origin.rstrip("/") + self.path,
                        headers=headers,
                        content=content,
                    ) as response:
                        self.send_response(response.status_code)
                        for name, value in response.headers.multi_items():
                            if name.lower() not in _HOP_HEADERS | {"server", "date"}:
                                self.send_header(name, value)
                        self.end_headers()
                        sent = True
                        observed = bytearray()
                        try:
                            for block in response.iter_raw():
                                if kind and len(observed) < _BODY_LIMIT:
                                    observed.extend(block[: _BODY_LIMIT - len(observed)])
                                self.wfile.write(block)
                        finally:
                            if kind:
                                _response_event(
                                    timeline,
                                    kind,
                                    response.status_code,
                                    bytes(observed),
                                    started,
                                    self.headers.get("Authorization", "").removeprefix("Bearer "),
                                )
                except (httpx.TransportError, OSError, ValueError):
                    if not sent:
                        if kind:
                            timeline.record(kind, http_status=None, started_at_epoch=started)
                        self.send_error(502)

        with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join()
