"""Attempt-local OpenAI-compatible Chat Completions metering."""

import json
import math
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from typing import Any

import httpx

from agent_testbed.contracts import WorkerRequest
from agent_testbed.io import MAX_FILE_BYTES, canonical, identifier

JOURNAL = "model-gateway.jsonl"


def gateway_parameters(payload: dict[str, Any]) -> dict[str, Any]:
    values = {
        key: payload[key]
        for key in ("temperature", "top_p", "seed", "max_tokens", "max_completion_tokens")
        if type(payload.get(key)) is int
        or (type(payload.get(key)) is float and math.isfinite(payload[key]))
    }
    effort = payload.get("reasoning_effort")
    if effort in ("none", "minimal", "low", "medium", "high", "xhigh"):
        values["reasoning_effort"] = effort
    thinking = payload.get("thinking")
    if isinstance(thinking, dict):
        thinking = thinking.get("type")
    if thinking in ("enabled", "disabled"):
        values["thinking"] = thinking
    return values


def _actor(body: dict[str, Any]) -> dict[str, str]:
    for message in body.get("messages", []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        if isinstance(content, str) and (
            match := re.search(
                r"(?m)^## Your task\nTask id: (T-\d{1,8})\nRole:[ \t]+([a-z_-]{1,40})$",
                content,
            )
        ):
            return {"task_id": match[1], "task_role": match[2], "role_source": "prompt"}
    return {}


@contextmanager
def measured_worker(request: WorkerRequest, attempt: Path) -> Iterator[WorkerRequest]:
    configured = request.model_profile
    assert configured and configured.gateway is not None
    profile = configured
    options = configured.gateway
    journal = attempt / JOURNAL
    # An empty journal establishes that the gateway observed zero calls.
    journal.touch(exist_ok=False)
    credential = os.environ["TESTBED_ACTIVE_MODEL_KEY"]
    access = secrets.token_urlsafe(24)
    gate = Lock()
    admitted = 0
    reported_tokens = 0
    usage_unavailable = False
    active = True

    def record(row: dict[str, Any]) -> None:
        with journal.open("ab") as stream:
            stream.write(canonical(row) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())

    with httpx.Client(timeout=httpx.Timeout(210.0, connect=10.0), trust_env=False) as upstream:

        class Relay(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                pass

            def reject(self, status: int, message: str) -> None:
                payload = canonical({"error": {"message": message}})
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                nonlocal admitted, reported_tokens, usage_unavailable
                if self.path != "/v1/chat/completions":
                    self.reject(404, "Unsupported gateway route")
                    return
                if not secrets.compare_digest(
                    self.headers.get("Authorization", ""), f"Bearer {access}"
                ):
                    self.reject(401, "Invalid attempt credential")
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= MAX_FILE_BYTES:
                        raise ValueError
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict) or payload.get("model") != profile.model:
                        raise ValueError
                    if not isinstance(payload.get("messages"), list):
                        raise ValueError
                except (ValueError, RecursionError):
                    self.reject(400, "Invalid request or unexpected model")
                    return
                with gate:
                    if not active:
                        return
                    denied = None
                    if options.request_limit is not None and admitted >= options.request_limit:
                        denied = "request_limit"
                    elif options.reported_token_limit is not None:
                        if reported_tokens >= options.reported_token_limit:
                            denied = "reported_token_limit"
                        elif usage_unavailable:
                            denied = "usage_unavailable"
                    if denied is None:
                        admitted += 1
                    row = {
                        "request": identifier("call"),
                        "started_at": time.time(),
                        "requested_model": profile.model,
                        "admitted": denied is None,
                        **_actor(payload),
                    }
                    if denied:
                        row["denial_reason"] = denied
                    record(row)
                if denied:
                    self.reject(429, f"Attempt model admission denied ({denied})")
                    return
                streaming = payload.get("stream") is True
                applied: dict[str, Any] = {}
                if options.temperature is not None:
                    applied["temperature"] = options.temperature
                if options.max_output_tokens is not None:
                    limit_name = (
                        "max_completion_tokens"
                        if "max_completion_tokens" in payload
                        else "max_tokens"
                    )
                    current = payload.get(limit_name)
                    applied[limit_name] = (
                        min(current, options.max_output_tokens)
                        if isinstance(current, int) and current > 0
                        else options.max_output_tokens
                    )
                if options.thinking is not None:
                    applied["thinking"] = {"type": options.thinking}
                if streaming:
                    requested = payload.get("stream_options")
                    applied["stream_options"] = {
                        **(requested if isinstance(requested, dict) else {}),
                        "include_usage": True,
                    }
                payload.update(applied)
                outcome: dict[str, Any] = {
                    "request": row["request"],
                    "parameters": gateway_parameters(payload),
                }
                accounted: int | None = None

                def inspect(body: bytes) -> None:
                    nonlocal accounted, reported_tokens
                    try:
                        decoded = json.loads(body)
                    except (ValueError, RecursionError):
                        return
                    if not isinstance(decoded, dict):
                        return
                    if isinstance(decoded.get("model"), str):
                        outcome["model"] = decoded["model"][:160]
                    if isinstance(usage := decoded.get("usage"), dict):
                        counts = {
                            key: usage[key]
                            for key in ("prompt_tokens", "completion_tokens")
                            if type(usage.get(key)) is int and usage[key] >= 0
                        }
                        details = usage.get("prompt_tokens_details")
                        if isinstance(details, dict):
                            cached = details.get("cached_tokens")
                            if type(cached) is int and cached >= 0:
                                counts["cached_tokens"] = cached
                        outcome["usage"] = counts
                        if "prompt_tokens" in counts and "completion_tokens" in counts:
                            total = counts["prompt_tokens"] + counts["completion_tokens"]
                            with gate:
                                reported_tokens += total - (accounted or 0)
                                accounted = total

                replied = False
                try:
                    with upstream.stream(
                        "POST",
                        profile.base_url.rstrip("/") + "/chat/completions",
                        headers={"Authorization": f"Bearer {credential}"},
                        json=payload,
                    ) as response:
                        outcome["status"] = response.status_code
                        outcome["headers_received_at"] = time.time()
                        with gate:
                            if active:
                                record(
                                    {
                                        "request": row["request"],
                                        "headers_received_at": outcome["headers_received_at"],
                                    }
                                )
                        if not response.is_success:
                            replied = True
                            self.reject(
                                response.status_code,
                                "Configured model endpoint rejected the request",
                            )
                        elif streaming:
                            self.send_response(response.status_code)
                            self.send_header("Content-Type", "text/event-stream")
                            self.end_headers()
                            replied = True
                            for line in response.iter_lines():
                                if line.startswith("data:"):
                                    inspect(line[5:].strip().encode())
                                self.wfile.write(line.encode() + b"\n")
                        else:
                            # This endpoint returns a single completion, not a file download.
                            received = bytearray()
                            for block in response.iter_bytes():
                                received.extend(block)
                                if len(received) > MAX_FILE_BYTES:
                                    raise ValueError("Model response exceeds gateway limit")
                            body = bytes(received)
                            inspect(body)
                            self.send_response(response.status_code)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            replied = True
                            self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    outcome["client_disconnected_at"] = time.time()
                except (httpx.HTTPError, OSError, ValueError):
                    outcome["relay_error"] = "transport"
                    if not replied:
                        self.reject(502, "Configured model endpoint could not be reached")
                finally:
                    outcome["finished_at"] = time.time()
                    with gate:
                        if active:
                            if accounted is None:
                                usage_unavailable = True
                            record(outcome)

        with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as server:
            thread = Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
            )
            thread.start()
            os.environ["TESTBED_ACTIVE_MODEL_KEY"] = access
            try:
                yield request.model_copy(
                    update={
                        "model_profile": profile.model_copy(
                            update={
                                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                            }
                        )
                    }
                )
            finally:
                os.environ["TESTBED_ACTIVE_MODEL_KEY"] = credential
                with gate:
                    active = False
                server.shutdown()
                thread.join()
