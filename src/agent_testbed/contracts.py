"""Versioned, strict data contracts. Public tasks never contain grading assets."""

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal["1"] = "1"


class Asset(Contract):
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class OutputSpec(Contract):
    path: str
    kind: Literal["json", "csv"]
    json_schema: dict[str, Any] | None = None
    columns: list[str] | None = None

    @model_validator(mode="after")
    def validate_shape(self) -> "OutputSpec":
        if self.kind == "json" and (self.json_schema is None or self.columns is not None):
            raise ValueError("JSON outputs require json_schema, not columns")
        if self.kind == "csv" and (not self.columns or self.json_schema is not None):
            raise ValueError("CSV outputs require columns, not json_schema")
        if self.columns and len(set(self.columns)) != len(self.columns):
            raise ValueError("CSV column names must be unique")
        return self


class ToolFault(Contract):
    operation: Literal["read_input", "submit_artifacts"]
    target: str


class TaskSpec(Contract):
    task_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    revision: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    inputs: list[Asset] = Field(min_length=1)
    outputs: list[OutputSpec] = Field(min_length=1)
    fixture_driver: Literal["extract_contract", "reconcile_orders"] | None = None
    scenario: Literal["parallel", "handoff", "recovery"] | None = None
    tool_fault: ToolFault | None = None

    @model_validator(mode="after")
    def unique_paths(self) -> "TaskSpec":
        for paths in ([a.path for a in self.inputs], [o.path for o in self.outputs]):
            if len(paths) != len(set(paths)):
                raise ValueError("Input and output paths must be unique")
        if self.tool_fault:
            if self.scenario != "recovery":
                raise ValueError("Only recovery tasks can inject a tool fault")
            targets = (
                {asset.path for asset in self.inputs}
                if self.tool_fault.operation == "read_input"
                else {"submission"}
            )
            if self.tool_fault.target not in targets:
                raise ValueError("The fault target must be a declared input or the submission")
        return self


class SuiteSpec(Contract):
    suite_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    revision: str = Field(min_length=1)
    tasks: list[str] = Field(min_length=1)


class ExecutionConfig(Contract):
    mode: Literal["mock", "offline-benchmark", "live-benchmark"] = "mock"
    max_concurrent_runs: Literal[1] = 1
    infrastructure_retries: Literal[0] = 0
    wall_time_seconds: int = Field(default=30, ge=1, le=3600)
    sandbox: Literal["process", "bubblewrap"] = "process"


class Limits(Contract):
    real_model_requests: Literal[0] | None = 0
    experiment_total_tokens: Literal[0] | None = 0


class ModelGatewayProfile(Contract):
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_output_tokens: int | None = Field(default=None, ge=1)
    thinking: Literal["enabled", "disabled"] | None = None
    request_limit: int | None = Field(default=None, ge=1)
    reported_token_limit: int | None = Field(default=None, ge=1)


class ModelProfile(Contract):
    model: str = Field(min_length=1)
    base_url: str = Field(pattern=r"^https?://[^\s]+$")
    api_key_env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]*$")
    gateway: ModelGatewayProfile | None = None

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        parts = urlsplit(value)
        if (
            not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or (parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1", "::1"})
        ):
            raise ValueError(
                "Model URL must be HTTPS or loopback HTTP without credentials or query"
            )
        return value


class LocalBB(Contract):
    binary: str = Field(min_length=1)
    extension: str = Field(min_length=1)
    pi_install: str = Field(min_length=1)
    delivery_handoff: Literal["completing_verifier"] | None = None


class SystemProfile(Contract):
    adapter: Literal["local-fixture", "bb-fixture", "crewai", "bb", "bb-local"]
    version: str = Field(min_length=1)
    coordination: Literal["commander", "concerto"] | None = None
    python: str | None = None
    role_prompt: str | None = None
    bb_url: str | None = None
    bb_token_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]*$")
    local_bb: LocalBB | None = None

    @model_validator(mode="after")
    def check_adapter(self) -> "SystemProfile":
        if self.adapter in {"bb", "bb-fixture"} and self.coordination is None:
            raise ValueError("A BB adapter needs a coordination mode")
        if self.adapter == "bb" and (not self.bb_url or not self.bb_token_env):
            raise ValueError("BB needs a dedicated origin and credential reference")
        if self.adapter == "crewai" and not self.role_prompt:
            raise ValueError("CrewAI needs a frozen role prompt")
        if self.adapter == "bb-local" and (not self.local_bb or self.coordination != "concerto"):
            raise ValueError("Local BB requires a managed Concerto deployment")
        if self.adapter != "bb-local" and self.local_bb:
            raise ValueError("Local BB paths require the bb-local adapter")
        return self


class ExperimentConfig(Contract):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    suite: str
    grading: str
    systems: list[str] = Field(min_length=1)
    system_profiles: dict[str, SystemProfile] = Field(default_factory=dict)
    repeats: int = Field(default=1, ge=1, le=100)
    backend: Literal["inspect"] = "inspect"
    model_profile: ModelProfile | None = None
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    limits: Limits = Field(default_factory=Limits)

    @field_validator("systems")
    @classmethod
    def unique_systems(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("System IDs must be unique")
        return values

    @model_validator(mode="after")
    def validate_mode(self) -> "ExperimentConfig":
        if self.execution.mode == "mock":
            if (
                self.model_profile
                or self.system_profiles
                or not set(self.systems) <= {"mock-pass", "mock-wrong-answer"}
            ):
                raise ValueError("Mock mode only supports the built-in mock systems")
        else:
            if set(self.systems) != self.system_profiles.keys():
                raise ValueError("Every benchmark system needs exactly one frozen profile")
            live = self.execution.mode == "live-benchmark"
            allowed = {"bb", "bb-local", "crewai"} if live else {"bb-fixture", "local-fixture"}
            if {profile.adapter for profile in self.system_profiles.values()} - allowed:
                raise ValueError("System adapters must match the experiment mode")
            if live != (self.model_profile is not None):
                raise ValueError("Only live benchmark mode requires a model profile")
            if self.execution.sandbox != "process":
                raise ValueError("The benchmark runners currently require process execution")
        expected_limit = None if self.model_profile else 0
        if (
            self.limits.real_model_requests != expected_limit
            or self.limits.experiment_total_tokens != expected_limit
        ):
            raise ValueError("Offline limits are zero and live usage is observed")
        return self


class GradingRule(Contract):
    task_id: str
    task_revision: str
    output_path: str
    kind: Literal["exact_json", "csv_rows"]
    expected: Asset


class GradingSpec(Contract):
    grader_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    revision: str = Field(min_length=1)
    rules: list[GradingRule] = Field(min_length=1)


class RunSpec(Contract):
    run_id: str
    task_id: str
    task_revision: str
    system_id: str
    repeat_index: int = Field(ge=1)


class Usage(Contract):
    source: Literal["no-model-mock", "framework", "gateway"] = "no-model-mock"
    complete: bool = True
    real_model_requests: int | None = Field(default=0, ge=0)
    input_tokens: int | None = Field(default=0, ge=0)
    output_tokens: int | None = Field(default=0, ge=0)
    model_cost: float | None = Field(default=0, ge=0)
    observed_model_requests: int | None = Field(default=None, ge=0)
    # Zero model cost is established by no model calls, not by a price estimate.


class Artifact(Contract):
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(ge=0)


class Snapshot(Contract):
    snapshot_id: str
    run_id: str
    attempt_id: str
    artifacts: list[Artifact]


class SubmissionSnapshot(Contract):
    sequence: int = Field(ge=1)
    received_at_epoch: float
    snapshot: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class SubmissionHistory(Contract):
    complete: bool
    snapshots: list[SubmissionSnapshot]


class RunResult(Contract):
    run: RunSpec
    attempt_id: str
    execution_status: Literal["finished", "agent_error", "infra_error", "timed_out", "cancelled"]
    self_reported_success: bool | None
    started_at: str
    finished_at: str
    elapsed_seconds: float = Field(ge=0)
    inspect_log: str | None
    snapshot: str
    usage: Usage | None
    cleanup_status: Literal["pending", "confirmed", "unknown", "not_applicable"] = "not_applicable"
    error: str | None = None
    tool_events: str | None = None
    framework_log: str | None = None
    evidence_hashes: dict[str, str] = Field(default_factory=dict)
    cleanup_seconds: float | None = Field(default=None, ge=0)
    execution_started_at_epoch: float | None = None
    submission_history: SubmissionHistory | None = None
    framework_events: str | None = None


class WorkerRequest(Contract):
    run: RunSpec
    task: TaskSpec
    attempt_id: str
    wall_time_seconds: int = Field(ge=1, le=3600)
    system: SystemProfile | None = None
    model_profile: ModelProfile | None = None
    deadline: float | None = None


class WorkerOutcome(Contract):
    run_id: str
    attempt_id: str
    execution_status: Literal["finished", "agent_error", "infra_error", "timed_out"]
    self_reported_success: bool | None
    inspect_log: str | None
    usage: Usage | None
    error: str | None = None
    finished_at_epoch: float | None = None
    cleanup_status: Literal["confirmed", "unknown"] | None = None
    cleanup_seconds: float | None = Field(default=None, ge=0)


class RuleResult(Contract):
    rule_id: str
    output_path: str
    passed: bool
    explanation: str


class SubmissionScore(Contract):
    submission: SubmissionSnapshot
    snapshot_id: str
    status: Literal["passed", "failed", "grader_error"]
    rules: list[RuleResult]
    error: str | None = None


class ScoreResult(Contract):
    score_id: str
    run_id: str
    snapshot_id: str
    grader_id: str
    grader_revision: str
    grading_hash: str
    created_at: str
    status: Literal["passed", "failed", "grader_error"]
    rules: list[RuleResult]
    error: str | None = None
    submission_scores: list[SubmissionScore] | None = None
