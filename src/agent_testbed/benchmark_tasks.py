"""Shared tool wiring and deterministic agents for offline benchmark exercises."""

import csv
import io
from collections.abc import Sequence
from pathlib import Path

from agent_testbed.contracts import WorkerRequest
from agent_testbed.io import TestbedError, contained_path, ensure_json, write_new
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


def collect_tools(request: WorkerRequest, attempt: Path) -> None:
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


def fixture_delivery(request: WorkerRequest, tools: TaskTools) -> dict[str, str]:
    if request.task.task_id != "recovery-read":
        raise TestbedError("No offline fixture agent for this task")
    inputs = [_read_with_retry(tools, asset.path) for asset in request.task.inputs]
    return {"totals.csv": _totals(inputs)}


def execute_fixture(request: WorkerRequest, tools: TaskTools) -> None:
    files = fixture_delivery(request, tools)
    try:
        tools.submit_artifacts(files)
    except TaskToolError as exc:
        if str(exc) != "temporarily unavailable":
            raise
        tools.submit_artifacts(files)
