"""Attempt-local task tools with durable failure injection and submission receipts."""

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_testbed.io import TestbedError, canonical, contained_path, read_bytes

MAX_SUBMISSION_BYTES = 1024 * 1024
SUBMISSION_DESCRIPTION = "Submit all required files with their complete UTF-8 text as values."


def submission_files_schema(paths: list[str]) -> dict[str, Any]:
    """Expose the declared filenames to the model as explicit object properties."""
    return {
        "type": "object",
        "properties": {path: {"type": "string"} for path in paths},
        "required": paths,
        "additionalProperties": False,
    }


class TaskToolError(TestbedError):
    """An error that can be returned directly to a task participant."""


class TaskTools:
    def __init__(
        self,
        journal: Path,
        inputs: Path,
        input_names: list[str],
        output_names: list[str],
        fault: tuple[str, str] | None,
        deadline: float,
    ):
        self.journal = journal
        self.inputs = inputs
        self.input_names = frozenset(input_names)
        self.output_names = frozenset(output_names)
        self.fault = fault
        self.deadline = deadline
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "sequence INTEGER PRIMARY KEY, at REAL NOT NULL, operation TEXT NOT NULL, "
                "target TEXT NOT NULL, result TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS artifacts "
                "(path TEXT PRIMARY KEY, content TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts (sequence INTEGER PRIMARY KEY, "
                "metadata TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS submission_files (sequence INTEGER NOT NULL, "
                "path TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY (sequence,path))"
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.journal, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def _operation(
        self, operation: str, target: str, success: str
    ) -> Iterator[tuple[sqlite3.Connection, int]]:
        error = None
        with self._transaction() as db:
            at = time.time()
            if (
                at >= self.deadline
                or db.execute("SELECT 1 FROM events WHERE operation='close'").fetchone()
            ):
                error = "deadline"
            elif (
                self.fault == (operation, target)
                and not db.execute(
                    "SELECT 1 FROM events WHERE result='temporarily unavailable'"
                ).fetchone()
            ):
                error = "temporarily unavailable"
            event = db.execute(
                "INSERT INTO events(at,operation,target,result) VALUES(?,?,?,?)",
                (at, operation, target, error or success),
            )
            if error is None:
                assert event.lastrowid is not None
                yield db, event.lastrowid
        if error:
            raise TaskToolError(error)

    def read_input(self, path: str) -> str:
        if path not in self.input_names:
            raise TaskToolError("unknown input")
        with self._operation("read_input", path, "read"):
            return read_bytes(contained_path(self.inputs, path)).decode("utf-8")
        raise AssertionError("tool operation did not run or report an error")

    def submit_artifacts(self, files: dict[str, str]) -> None:
        if not files or not files.keys() <= self.output_names:
            raise TaskToolError("submission must contain declared outputs")
        if len(canonical(files)) > MAX_SUBMISSION_BYTES:
            raise TaskToolError("submission is too large")
        with self._operation("submit_artifacts", "submission", "accepted") as (db, sequence):
            artifacts = {}
            for path, content in files.items():
                payload = content.encode("utf-8")
                artifacts[path] = {
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            db.execute("DELETE FROM artifacts")
            db.executemany("INSERT INTO artifacts VALUES(?,?)", files.items())
            db.executemany(
                "INSERT INTO submission_files VALUES(?,?,?)",
                ((sequence, path, content) for path, content in files.items()),
            )
            metadata = canonical({"version": sequence, "artifacts": artifacts}).decode("utf-8")
            db.execute("INSERT INTO receipts VALUES(?,?)", (sequence, metadata))

    def close(self) -> None:
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM events WHERE operation='close'").fetchone():
                db.execute(
                    "INSERT INTO events(at,operation,target,result) VALUES(?,'close','','closed')",
                    (time.time(),),
                )

    def accepted_artifacts(self) -> dict[str, str]:
        with self._transaction() as db:
            return dict(db.execute("SELECT path,content FROM artifacts").fetchall())

    def submissions(self) -> tuple[list[tuple[int, float, dict[str, bytes]]], bool]:
        with self._transaction() as db:
            history = []
            complete = True
            for receipt in db.execute(
                "SELECT sequence,at,metadata FROM receipts JOIN events USING(sequence) "
                "ORDER BY sequence"
            ):
                sequence = receipt["sequence"]
                files = {
                    row["path"]: row["content"].encode()
                    for row in db.execute(
                        "SELECT path,content FROM submission_files WHERE sequence=?", (sequence,)
                    )
                }
                if not files:
                    # Journals produced before snapshot capture only retained the final payload.
                    complete = False
                    continue
                artifacts = json.loads(receipt["metadata"])["artifacts"]
                if files.keys() != artifacts.keys() or any(
                    len(content) != artifacts[path]["size"]
                    or hashlib.sha256(content).hexdigest() != artifacts[path]["sha256"]
                    for path, content in files.items()
                ):
                    raise TestbedError("Submission bytes disagree with the immutable receipt")
                history.append((sequence, receipt["at"], files))
            return history, complete

    def events(self) -> list[dict[str, Any]]:
        with self._transaction() as db:
            records = []
            for row in db.execute(
                "SELECT events.*,receipts.metadata FROM events LEFT JOIN receipts USING(sequence) "
                "ORDER BY sequence"
            ):
                record = dict(row)
                metadata = record.pop("metadata")
                if metadata is not None:
                    record["receipt"] = json.loads(metadata)
                records.append(record)
            return records
