"""Shared tool wiring and deterministic agents for offline benchmark exercises."""

import csv
import io
import json
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from agent_testbed.contracts import SubmissionHistory, SubmissionSnapshot, WorkerRequest
from agent_testbed.io import TestbedError, contained_path, ensure_json, sha256_file, write_new
from agent_testbed.storage import freeze_files
from agent_testbed.task_tools import TaskToolError, TaskTools


def open_tools(request: WorkerRequest, attempt: Path) -> TaskTools:
    if request.deadline is None:
        raise TestbedError("Benchmark attempt has no recorded deadline")
    task = request.task
    fault = (task.tool_fault.operation, task.tool_fault.target) if task.tool_fault else None
    return TaskTools(
        attempt / "tools.sqlite",
        attempt / "work" / "inputs",
        [asset.path for asset in task.inputs],
        [output.path for output in task.outputs],
        fault,
        request.deadline,
    )


def collect_tools(request: WorkerRequest, attempt: Path, root: Path) -> SubmissionHistory:
    tools = open_tools(request, attempt)
    tools.close()
    for name, content in tools.accepted_artifacts().items():
        path = contained_path(attempt / "work" / "output", name)
        data = content.encode()
        if path.exists():
            if not path.is_file() or path.read_bytes() != data:
                raise TestbedError("Existing output disagrees with the accepted tool receipt")
        else:
            write_new(path, data)
    ensure_json(attempt / "tool-events.json", tools.events())
    versions, complete = tools.submissions()
    snapshots = []
    for sequence, received_at, files in versions:
        target = attempt / "submissions" / str(sequence)
        frozen = freeze_files(files, target, request.run.run_id, request.attempt_id)
        if {a.path for a in frozen.artifacts} != files.keys() or any(
            (target / "artifacts" / artifact.path).read_bytes() != files[artifact.path]
            for artifact in frozen.artifacts
        ):
            raise TestbedError("Existing submission snapshot disagrees with the tool receipt")
        manifest = target / "manifest.json"
        snapshots.append(
            SubmissionSnapshot(
                sequence=sequence,
                received_at_epoch=received_at,
                snapshot=str(manifest.relative_to(root)),
                sha256=sha256_file(manifest),
            )
        )
    return SubmissionHistory(complete=complete, snapshots=snapshots)


def _read_with_retry(tools: TaskTools, name: str) -> str:
    try:
        return tools.read_input(name)
    except TaskToolError as exc:
        if str(exc) != "temporarily unavailable":
            raise
    return tools.read_input(name)


def _totals(sources: list[str]) -> str:
    amounts: dict[str, int] = {}
    for source in sources:
        for row in csv.DictReader(io.StringIO(source)):
            order = row["order"]
            amounts[order] = amounts.get(order, 0) + int(row["amount"])
    return _csv(["order", "total"], sorted(amounts.items()))


def _csv(columns: list[str], rows: Sequence[Sequence[str | int]]) -> str:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(rows)
    return output.getvalue()


def _contracts(names: list[str], inputs: list[str]) -> str:
    amounts: dict[str, set[int]] = defaultdict(set)
    sources: dict[str, set[str]] = defaultdict(set)
    for name, source in zip(names, inputs, strict=True):
        for row in json.loads(source):
            amounts[row["id"]].add(row["amount"])
            sources[row["id"]].add(name)
    return json.dumps(
        {
            "contracts": [
                {
                    "id": key,
                    "amounts": sorted(amounts[key]),
                    "sources": sorted(sources[key]),
                    "conflict": len(amounts[key]) > 1,
                }
                for key in sorted(amounts)
            ],
        }
    )


def _region_reconciliation(expected: str, actual: str) -> str:
    results: list[dict[tuple[str, str], list[int]]] = []
    for source in (expected, actual):
        values: dict[tuple[str, str], list[int]] = defaultdict(list)
        for row in csv.DictReader(io.StringIO(source)):
            values[row["region"], row["order"]].append(int(row["amount"]))
        results.append(values)
    before, after = results
    rows: list[tuple[str, ...]] = []
    for region, order in sorted(before.keys() | after.keys()):
        key = region, order
        left, right = before.get(key, []), after.get(key, [])
        if left == right and len(left) == 1:
            continue
        issue = (
            "duplicate"
            if max(len(left), len(right)) > 1
            else "missing_actual"
            if not right
            else "missing_expected"
            if not left
            else "amount_mismatch"
        )
        rows.append(
            (region, order, issue, str(sum(left)) if left else "", str(sum(right)) if right else "")
        )
    return _csv(["region", "order", "issue", "expected", "actual"], rows)


def _handoff_clauses(source: str) -> dict[str, str]:
    clauses = sorted(json.loads(source), key=lambda entry: entry["id"])
    return {
        "clauses.json": json.dumps({"clauses": clauses}),
        "risks.csv": _csv(
            ["clause_id", "risk"],
            [(clause["id"], "long_payment_term") for clause in clauses if clause["days"] > 60],
        ),
    }


def _handoff_ledger(source: str) -> dict[str, str]:
    entries = sorted(csv.DictReader(io.StringIO(source)), key=lambda row: row["entry"])
    ledger = [
        (row["entry"], int(row["amount"]) * (100 if row["unit"] == "major" else 1))
        for row in entries
    ]
    return {
        "ledger.json": json.dumps({"entries": [{"id": entry, "cents": n} for entry, n in ledger]}),
        "anomalies.csv": _csv(
            ["entry", "reason"],
            [(entry, "negative_balance") for entry, n in ledger if n < 0],
        ),
    }


def fixture_delivery(request: WorkerRequest, tools: TaskTools) -> dict[str, str]:
    names = [asset.path for asset in request.task.inputs]
    inputs = [_read_with_retry(tools, name) for name in names]
    match request.task.task_id:
        case "recovery-read" | "recovery-submit" | "practice-recovery":
            files = {"totals.csv": _totals(inputs)}
        case "parallel-contracts":
            files = {"contracts.json": _contracts(names, inputs)}
        case "parallel-regions":
            files = {"reconciliation.csv": _region_reconciliation(*inputs)}
        case "handoff-clauses":
            files = _handoff_clauses(inputs[0])
        case "handoff-ledger":
            files = _handoff_ledger(inputs[0])
        case _:
            raise TestbedError("No offline fixture agent for this task")
    return files


def execute_fixture(request: WorkerRequest, tools: TaskTools) -> None:
    files = fixture_delivery(request, tools)
    try:
        tools.submit_artifacts(files)
    except TaskToolError as exc:
        if str(exc) != "temporarily unavailable":
            raise
        tools.submit_artifacts(files)
