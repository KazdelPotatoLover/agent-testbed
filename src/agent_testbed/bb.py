"""Bounded BB HTTP adapter. No live endpoint or evaluation is contacted by default."""

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from agent_testbed.bb_contracts import (
    BB_SOURCE_COMMIT,
    BB_VERIFIED_BUILDS,
    BBActivity,
    BBArtifact,
    BBCall,
    BBCapabilities,
    BBCoordination,
    BBHandle,
    BBLifecycle,
    BBObservation,
    BBUsage,
)
from agent_testbed.io import (
    MAX_FILE_BYTES,
    TestbedError,
    digest,
    ensure_json,
    read_json,
    write_json_new,
    write_new,
)
from agent_testbed.processes import controller_lock

BBExecutionState = Literal[
    "queued", "running", "blocked", "finished", "agent_error", "cancelled", "cancel_requested"
]


class BBError(TestbedError):
    """Sanitized errors: never include response bodies, credentials or request reprs."""


class BBTransportUncertain(BBError):
    pass


def _id(value: str, *, board: bool = False) -> str:
    pattern = r"BB-[0-9]+" if board else r"[A-Za-z0-9_-]{1,128}"
    if not re.fullmatch(pattern, value):
        raise BBError("Invalid BB resource identity")
    return value


class BBClient:
    def __init__(
        self,
        base_url: str,
        token: SecretStr,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        parts = urlsplit(base_url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or any(p in {".", ".."} for p in parts.path.split("/"))
        ):
            raise BBError("BB base URL must have a fixed origin/path without credentials or query")
        if parts.scheme == "http" and parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise BBError("Plain HTTP is only supported on loopback")
        if not token.get_secret_value() or any(c in token.get_secret_value() for c in "\r\n"):
            raise BBError("A valid BB operator credential is required")
        if not 0 < timeout <= 60:
            raise BBError("BB timeout must be between zero and sixty seconds")
        self.origin = base_url.rstrip("/") + "/"
        self._http = httpx.Client(
            base_url=self.origin,
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str | int] | None = None,
        max_bytes: int = 2 * 1024 * 1024,
    ) -> tuple[bytes, httpx.Headers]:
        if path.startswith("/") or ".." in path or ":" in path:
            raise BBError("Only fixed relative BB API paths are permitted")
        try:
            with self._http.stream(method, path, json=body, params=params) as response:
                if not 200 <= response.status_code < 300:
                    # Never follow redirects or expose a server-supplied error/body.
                    raise BBError(f"BB {method} rejected with HTTP {response.status_code}")
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise BBError("BB response exceeds the permitted size")
                return bytes(content), response.headers
        except httpx.TransportError:
            raise BBTransportUncertain(
                f"BB {method} transport failed; remote outcome may be unknown; no retry was sent"
            ) from None

    def data(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str | int] | None = None,
    ) -> tuple[Any, httpx.Headers]:
        content, headers = self._request(method, path, body=body, params=params)
        try:
            envelope = json.loads(content)
        except (ValueError, RecursionError):
            raise BBError("BB returned malformed JSON") from None
        if (
            not isinstance(envelope, dict)
            or envelope.get("err", "missing") is not None
            or envelope.get("msg") != "OK"
            or "data" not in envelope
        ):
            raise BBError("BB returned an invalid or unsuccessful response envelope")
        return envelope["data"], headers

    def board_data(self, board_id: str, path: str) -> Any:
        return self.data("GET", f"b/{_id(board_id, board=True)}/api/{path}")[0]

    def pages(
        self, board_id: str, resource: Literal["artifacts", "usage/calls"]
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        seen = set()
        limit = 200
        for page in range(50):
            data, headers = self.data(
                "GET",
                f"b/{_id(board_id, board=True)}/api/{resource}",
                params={"limit": limit, "offset": page * limit},
            )
            if not isinstance(data, list) or len(data) > limit:
                raise BBError("BB pagination response is not a bounded array")
            for record in data:
                if not isinstance(record, dict) or not isinstance(record.get("id"), str):
                    raise BBError("BB page contains a record without identity")
                if record["id"] in seen:
                    raise BBError("BB pagination changed or contains duplicate identities")
                seen.add(record["id"])
                records.append(record)
            total = headers.get("X-Total-Count")
            if total is not None:
                if not total.isdigit() or int(total) < len(records):
                    raise BBError("BB pagination total is inconsistent")
                if len(records) == int(total):
                    return records
            if len(data) < limit:
                if total is not None and int(total) != len(records):
                    raise BBError("BB pagination ended before the reported total")
                return records
        raise BBError("BB pagination exceeded the configured page bound")


class BBHttpAdapter:
    """Attach/read/cancel/collect for source-verified APIs; runner integration is deferred."""

    def __init__(self, client: BBClient):
        self.client = client

    @staticmethod
    def capabilities() -> BBCapabilities:
        return BBCapabilities()

    def verify_version(self, expected_build_version: str) -> None:
        if expected_build_version not in BB_VERIFIED_BUILDS:
            raise BBError("BB build is not the source version inspected for this adapter")
        version, _ = self.client.data("GET", "api/version")
        if not isinstance(version, dict) or version.get("version") != expected_build_version:
            raise BBError("BB reported build version does not match the explicit expected version")

    def attach_existing(
        self,
        run_id: str,
        board_id: str,
        mode: Literal["commander", "concerto"],
        *,
        expected_build_version: str,
    ) -> BBHandle:
        self.verify_version(expected_build_version)
        handle = BBHandle(
            origin=self.client.origin,
            run_id=run_id,
            board_id=board_id,
            mode=mode,
            source_commit=BB_VERIFIED_BUILDS[expected_build_version],
        )
        coordination = self._model(BBCoordination, self.client.board_data(board_id, "coordination"))
        if coordination.mode != mode or (
            mode == "commander" and coordination.commander_session is not True
        ):
            raise BBError("BB configured/effective coordination mode cannot be verified")
        return handle

    def create_draft(
        self,
        run_id: str,
        mode: Literal["commander", "concerto"],
        instruction: str,
        journal: Path,
        *,
        expected_build_version: str = BB_SOURCE_COMMIT[:7],
        task_models: tuple[str, ...] = (),
    ) -> BBHandle:
        """Create only a guided draft; never initializes discussion or confirms execution.

        BB has no native create idempotency. Persist intent before POST; ambiguous outcomes
        block another POST even after a process restart. The operator must reconcile them.
        """
        journal = journal.resolve()
        journal.mkdir(parents=True, exist_ok=True)
        key = digest([self.client.origin, run_id])
        intent: dict[str, Any] = {
            "origin": self.client.origin,
            "run_id": run_id,
            "mode": mode,
            "instruction": instruction,
        }
        if task_models or expected_build_version not in {BB_SOURCE_COMMIT, BB_SOURCE_COMMIT[:7]}:
            intent.update(build=expected_build_version, task_models=list(task_models))
        with controller_lock(journal):
            intent_path, handle_path = (
                journal / f"{key}.intent.json",
                journal / f"{key}.handle.json",
            )
            if intent_path.exists():
                if read_json(intent_path) != intent:
                    raise BBError("Create intent differs from the existing run binding")
                if handle_path.exists():
                    return BBHandle.model_validate(read_json(handle_path))
                raise BBTransportUncertain(
                    "Existing create intent has no confirmed handle; reconcile manually"
                )
            self.verify_version(expected_build_version)
            write_json_new(intent_path, intent)
            data, _ = self.client.data(
                "POST",
                "api/boards",
                body={
                    "name": f"agent-testbed:{run_id}",
                    "guided": True,
                    "original": instruction,
                    "coordination_mode": mode,
                    **({"task_models": list(task_models)} if task_models else {}),
                },
            )
            if not isinstance(data, dict) or not isinstance(data.get("id"), str):
                raise BBTransportUncertain(
                    "Create response has no project identity; reconcile manually"
                )
            handle = self._model(
                BBHandle,
                {
                    "origin": self.client.origin,
                    "run_id": run_id,
                    "board_id": data["id"],
                    "mode": mode,
                    "source_commit": BB_VERIFIED_BUILDS[expected_build_version],
                },
            )
            write_json_new(handle_path, handle.model_dump())
            return handle

    @staticmethod
    def _model[T: BaseModel](model: type[T], data: Any) -> T:
        try:
            return model.model_validate(data)
        except ValidationError:
            raise BBError("BB response does not match the pinned API contract") from None

    def _scope(self, handle: BBHandle) -> str:
        if handle.origin != self.client.origin or handle.source_commit not in BB_VERIFIED_BUILDS:
            raise BBError("Remote handle belongs to another origin or source contract")
        return _id(handle.board_id, board=True)

    def draft_snapshot(self, handle: BBHandle) -> dict[str, Any]:
        data = self.client.board_data(self._scope(handle), "project-draft")
        if not isinstance(data, dict) or not isinstance(data.get("draft"), dict):
            raise BBError("BB did not return a project draft")
        draft: dict[str, Any] = data["draft"]
        if (
            type(draft.get("version")) is not int
            or type(draft.get("confirmed_version")) is not int
            or not isinstance(draft.get("contract"), dict)
        ):
            raise BBError("BB draft version is missing")
        return draft

    def patch_draft(self, handle: BBHandle, version: int, patch: dict[str, Any]) -> None:
        self.client.data(
            "PATCH",
            f"b/{self._scope(handle)}/api/project-draft",
            body={"version": version, "patch": patch},
        )

    def confirm_draft(self, handle: BBHandle, version: int) -> None:
        self.client.data(
            "POST",
            f"b/{self._scope(handle)}/api/project-draft/confirm",
            body={"version": version},
        )

    def start_draft(
        self, handle: BBHandle, patch: dict[str, Any], journal: Path, deadline: float
    ) -> None:
        """Freeze a public draft and reconcile confirmation without replaying the POST."""
        with controller_lock(journal):
            draft = self.draft_snapshot(handle)
            intent = journal / "confirm-intent.json"
            if draft["confirmed_version"]:
                expected = {"board_id": handle.board_id, "version": draft["confirmed_version"]}
                if not intent.is_file() or read_json(intent) != expected:
                    raise BBError("Confirmed draft does not belong to the recorded launch")
                return
            if intent.exists():
                raise BBTransportUncertain("BB confirmation outcome needs reconciliation")
            if any(draft["contract"].get(key) != value for key, value in patch.items()):
                self.patch_draft(handle, draft["version"], patch)
                draft = self.draft_snapshot(handle)
            if time.time() < deadline:
                recorded = {"board_id": handle.board_id, "version": draft["version"]}
                ensure_json(intent, recorded)
                self.confirm_draft(handle, draft["version"])

    def poll(self, handle: BBHandle) -> BBObservation:
        board_id = self._scope(handle)
        lifecycle = self._model(BBLifecycle, self.client.board_data(board_id, "project/status"))
        activity = self._model(BBActivity, self.client.board_data(board_id, "activity"))
        quiet = (
            activity.running == activity.queued == 0
            and activity.active_agents == 0
            and activity.commander_status in {"idle", "concerto", "not_started"}
        )
        mapping: dict[str, BBExecutionState] = {
            "draft": "queued",
            "running": "running",
            "reviewing": "running",
            "waiting_user": "blocked",
            "blocked": "blocked",
            "paused": "blocked",
            "succeeded": "finished",
            "failed": "agent_error",
            "cancelled": "cancelled",
        }
        execution = mapping[lifecycle.status]
        if not quiet and lifecycle.status in {"succeeded", "failed", "cancelled"}:
            execution = "cancel_requested" if lifecycle.status == "cancelled" else "running"
        return BBObservation(
            lifecycle=lifecycle,
            execution_state=execution,
            self_reported_success=True if lifecycle.status == "succeeded" else None,
            observed_quiescent=quiet,
        )

    def cancel(self, handle: BBHandle, reason: str) -> dict[str, Any]:
        board_id = self._scope(handle)
        current = self._model(BBLifecycle, self.client.board_data(board_id, "project/status"))
        if current.status in {"cancelled", "succeeded", "failed"}:
            return {
                "request_accepted": False,
                "already_terminal": True,
                "termination_confirmed": False,
            }
        if not reason.strip():
            raise BBError("Cancellation reason must not be empty")
        data, _ = self.client.data(
            "POST",
            f"b/{board_id}/api/project/status",
            body={
                "version": current.version,
                "status": "cancelled",
                "reason": reason,
            },
        )
        updated = self._model(BBLifecycle, data)
        if updated.status != "cancelled" or updated.version <= current.version:
            raise BBError("BB did not acknowledge the versioned cancellation")
        return {
            "request_accepted": True,
            "version": updated.version,
            "termination_confirmed": False,
        }

    def cleanup(self, handle: BBHandle) -> dict[str, Any]:
        observed = self.poll(handle)
        return {
            "observed_quiescent": observed.observed_quiescent,
            "cleanup_status": "unknown",
            "termination_confirmed": False,
            "reason": "BB activity does not prove all remote resources or model requests stopped",
        }

    def usage(self, handle: BBHandle) -> dict[str, Any]:
        board_id = self._scope(handle)
        usage = self._model(BBUsage, self.client.board_data(board_id, "usage"))
        return usage.normalized()

    def calls(self, handle: BBHandle) -> list[BBCall]:
        return [
            self._model(BBCall, data)
            for data in self.client.pages(self._scope(handle), "usage/calls")
        ]

    def artifacts(self, handle: BBHandle) -> list[BBArtifact]:
        return [
            self._model(BBArtifact, data)
            for data in self.client.pages(self._scope(handle), "artifacts")
        ]

    def collect(self, handle: BBHandle, target: Path) -> Path:
        """Preserve verified raw artifacts; never execute/extract archives or use server paths."""
        before = self.poll(handle)
        if not before.observed_quiescent or before.lifecycle.status in {"running", "reviewing"}:
            raise BBError(
                "Project must be observably quiescent before collecting a stable delivery"
            )
        board_id = self._scope(handle)
        records = []
        total_bytes = 0
        artifacts = self.artifacts(handle)
        for artifact in artifacts:
            if artifact.size > MAX_FILE_BYTES or total_bytes + artifact.size > 100 * 1024 * 1024:
                raise BBError("BB artifacts exceed collection limits")
            content, _ = self.client._request(
                "GET",
                f"b/{board_id}/api/artifacts/{_id(artifact.id)}/download",
                max_bytes=MAX_FILE_BYTES,
            )
            if (
                len(content) != artifact.size
                or hashlib.sha256(content).hexdigest() != artifact.sha256
            ):
                raise BBError("BB artifact size or SHA-256 does not match its metadata")
            name = artifact.id + (".tar.gz" if artifact.kind == "snapshot" else ".bin")
            write_new(target / "artifacts" / name, content)
            total_bytes += len(content)
            records.append(
                {
                    "id": artifact.id,
                    "kind": artifact.kind,
                    "size": artifact.size,
                    "sha256": artifact.sha256,
                    "file": f"artifacts/{name}",
                }
            )
        usage = self.usage(handle)
        calls = [call.model_dump() for call in self.calls(handle)]
        after_artifacts = self.artifacts(handle)
        original_ids = sorted((a.id, a.kind, a.size, a.sha256) for a in artifacts)
        observed_ids = sorted((a.id, a.kind, a.size, a.sha256) for a in after_artifacts)
        if original_ids != observed_ids:
            raise BBError("BB artifact inventory changed; no stable manifest was published")
        after = self.poll(handle)
        if (
            after.lifecycle.version != before.lifecycle.version
            or after.lifecycle.status != before.lifecycle.status
            or not after.observed_quiescent
        ):
            raise BBError("BB project changed while collecting; no stable manifest was published")
        manifest = target / "manifest.json"
        write_json_new(
            manifest,
            {
                "handle": handle.model_dump(),
                "artifacts": records,
                "self_reported_success": before.self_reported_success,
                "external_score": None,
                "cleanup_status": "unknown",
                "snapshot_consistency": "observed_before_and_after_not_atomic_server_snapshot",
                "usage": usage,
                "model_calls": calls,
            },
        )
        return manifest
