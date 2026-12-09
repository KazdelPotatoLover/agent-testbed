import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_testbed.task_tools import TaskToolError, TaskTools


def test_fault_is_once_per_attempt_even_with_concurrent_readers(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "orders.csv").write_text("order,amount\nA,10\n")
    deadline = time.time() + 60

    def tools(attempt: str) -> TaskTools:
        return TaskTools(
            tmp_path / f"{attempt}.sqlite",
            inputs,
            ["orders.csv"],
            ["report.csv"],
            ("read_input", "orders.csv"),
            deadline,
        )

    def read() -> str:
        try:
            return tools("first").read_input("orders.csv")
        except TaskToolError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: read(), range(4)))
    assert results.count("temporarily unavailable") == 1
    assert results.count("order,amount\nA,10\n") == 3
    assert tools("first").read_input("orders.csv") == "order,amount\nA,10\n"
    with pytest.raises(TaskToolError, match="temporarily unavailable"):
        tools("second").read_input("orders.csv")


def test_late_submit_keeps_the_last_accepted_bundle(tmp_path: Path) -> None:
    db = tmp_path / "tools.sqlite"
    tools = TaskTools(db, tmp_path, [], ["report.csv"], None, time.time() + 60)
    tools.submit_artifacts({"report.csv": "order,amount\nA,10\n"})
    expired = TaskTools(db, tmp_path, [], ["report.csv"], None, time.time() - 1)
    with pytest.raises(TaskToolError, match="deadline"):
        expired.submit_artifacts({"report.csv": "order,amount\nA,99\n"})
    assert expired.accepted_artifacts() == {"report.csv": "order,amount\nA,10\n"}
    accepted, rejected = expired.events()
    assert accepted["result"] == "accepted"
    assert rejected["result"] == "deadline"
    assert accepted["receipt"]["version"] == accepted["sequence"]
    assert accepted["receipt"]["artifacts"]["report.csv"] == {
        "sha256": "83baddaf10d11880fee2a98ed2cbf59dfe8ff5876bbc66a2aa7c677eb3ae1e25",
        "size": 18,
    }
    assert "receipt" not in rejected
