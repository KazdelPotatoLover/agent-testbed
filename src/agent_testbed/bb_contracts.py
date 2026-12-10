"""BB wire contracts pinned to the inspected source; not external acceptance scores."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_testbed.contracts import Contract

BB_SOURCE_COMMIT = "c477e906aabe5e24bac32ebd9f1918e83aca8881"
BB_MAIN_SOURCE_COMMIT = "ff5d9e4cc13b5f92b4b6b2b0aedae24abe9aba46"
BB_VERIFIED_BUILDS = {
    version: source
    for source in (BB_SOURCE_COMMIT, BB_MAIN_SOURCE_COMMIT)
    for version in (source, source[:7])
}


class BBWire(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow", frozen=True)


class BBLifecycle(BBWire):
    status: Literal[
        "draft",
        "running",
        "reviewing",
        "waiting_user",
        "blocked",
        "paused",
        "succeeded",
        "failed",
        "cancelled",
    ]
    version: int = Field(ge=0)
    reason: str = ""


class BBActivity(BBWire):
    running: int = Field(ge=0)
    queued: int = Field(ge=0)
    active_agents: int | None = Field(ge=0)
    commander_status: str
    tasks: list[dict[str, Any]]


class BBCoordination(BBWire):
    mode: Literal["commander", "concerto"]
    commander_session: bool | None = None


class BBArtifact(BBWire):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    kind: Literal["file", "snapshot"] = "file"
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class BBCall(BBWire):
    id: str = Field(min_length=1)
    response_id: str
    source: Literal["tasks", "commander", "chat", "prepare"]
    owner_id: str
    model: str
    kind: str
    at: str
    usage: dict[str, Any]
    estimated_cost_micros: int | None = Field(ge=0)
    price_source: str


class BBUsage(BBWire):
    project_id: str
    currency: str
    record_status: Literal["complete", "incomplete", "collecting", "backfilling"]
    tokens: int | None = Field(default=None, ge=0)
    input: int | None = Field(default=None, ge=0)
    output: int | None = Field(default=None, ge=0)
    cache_read: int | None = Field(default=None, ge=0)
    cache_write: int | None = Field(default=None, ge=0)
    estimated_cost_micros: int | None = Field(default=None, ge=0)
    pending_task_records: int | None = Field(default=None, ge=0)
    missing_task_records: int | None = Field(default=None, ge=0)
    missing_thread_records: int | None = Field(default=None, ge=0)
    backfill_pending: bool | None = None

    def normalized(self) -> dict[str, Any]:
        inputs = (self.input, self.cache_read, self.cache_write)
        input_total = sum(v for v in inputs if v is not None) if None not in inputs else None
        total = (
            input_total + self.output
            if input_total is not None and self.output is not None
            else None
        )
        reasons = []
        if self.record_status != "complete":
            reasons.append(f"BB record_status={self.record_status}")
        if total is None or total != self.tokens:
            reasons.append("token categories missing or inconsistent")
        if self.estimated_cost_micros is None:
            reasons.append("estimated cost missing")
        gaps = (self.pending_task_records, self.missing_task_records, self.missing_thread_records)
        if None in gaps or any(v for v in gaps):
            reasons.append("usage coverage missing or incomplete")
        if self.backfill_pending is not False:
            reasons.append("backfill state incomplete or unknown")
        return {
            "source": "bb-reported",
            "integration_level": "black_box",
            "budget_enforcement": "observed",
            "complete": not reasons,
            "input_tokens_total": input_total,
            "output_tokens_total": self.output,
            "cached_input_tokens": self.cache_read,
            "cache_write_tokens": self.cache_write,
            "total_tokens": total,
            "reported_total_tokens": self.tokens,
            "estimated_cost_micros": self.estimated_cost_micros,
            "currency": self.currency,
            "missing_reasons": reasons,
        }


class BBHandle(Contract):
    source_commit: str = Field(
        default=BB_SOURCE_COMMIT, pattern=f"^({BB_SOURCE_COMMIT}|{BB_MAIN_SOURCE_COMMIT})$"
    )
    origin: str
    run_id: str = Field(min_length=1)
    board_id: str = Field(pattern=r"^BB-[0-9]+$")
    mode: Literal["commander", "concerto"]


class BBObservation(Contract):
    lifecycle: BBLifecycle
    execution_state: Literal[
        "queued", "running", "blocked", "finished", "agent_error", "cancelled", "cancel_requested"
    ]
    self_reported_success: bool | None
    observed_quiescent: bool
    termination_confirmed: Literal[False] = False


class BBCapabilities(Contract):
    source_commit: str = BB_SOURCE_COMMIT
    integration_level: Literal["black_box"] = "black_box"
    attach_existing_project: Literal[True] = True
    poll: Literal[True] = True
    cancel_request: Literal[True] = True
    collect_partial: Literal[True] = True
    termination_confirmation: Literal[False] = False
    native_start_idempotency: Literal[False] = False
    automatic_execution_start: Literal[False] = False
    model_admission_control: Literal[False] = False
    live_service_verified: Literal[False] = False
