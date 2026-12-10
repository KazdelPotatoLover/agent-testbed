"""Native CrewAI worker, loaded only inside the configured integration environment."""

import importlib.metadata
import os
from pathlib import Path

from pydantic import Field, create_model

from agent_testbed.contracts import Usage, WorkerRequest
from agent_testbed.io import TestbedError, ensure_json
from agent_testbed.task_tools import (
    SUBMISSION_DESCRIPTION,
    TaskToolError,
    TaskTools,
    submission_files_schema,
)


def execute_crewai(request: WorkerRequest, tools: TaskTools, attempt: Path) -> Usage:
    system = request.system
    assert system and request.model_profile
    version = importlib.metadata.version("crewai")
    if version != system.version:
        raise TestbedError("The CrewAI worker version differs from its frozen configuration")

    from crewai import LLM, Agent, Crew, Process, Task  # type: ignore[import-not-found]
    from crewai.tools import tool  # type: ignore[import-not-found]
    from crewai.tools.base_tool import Tool  # type: ignore[import-not-found]
    from openai import (
        APIConnectionError,
        AuthenticationError,
        InternalServerError,
        PermissionDeniedError,
        RateLimitError,
    )

    def read_input(path: str) -> str:
        """Read a named UTF-8 input supplied by the benchmark."""
        try:
            return tools.read_input(path)
        except TaskToolError as exc:
            return str(exc)

    def submit_artifacts(files: dict[str, str]) -> str:
        """Submit the complete bundle of named UTF-8 output files."""
        try:
            tools.submit_artifacts(files)
        except TaskToolError as exc:
            return str(exc)
        return "Submission accepted"

    profile = request.model_profile
    task = request.task
    output_paths = [output.path for output in task.outputs]
    names = ", ".join(output_paths)
    read_tool = tool("read_input")(read_input)
    submission_arguments = create_model(
        "SubmissionArguments",
        files=(dict[str, str], Field(json_schema_extra=submission_files_schema(output_paths))),
    )
    submit_tool = Tool(
        name="submit_artifacts",
        description=SUBMISSION_DESCRIPTION,
        func=submit_artifacts,
        args_schema=submission_arguments,
    )

    def agent(role: str, objective: str, task_tools: list[object]) -> Agent:
        model = LLM(
            model=profile.model,
            base_url=profile.base_url,
            api_key=os.environ["TESTBED_ACTIVE_MODEL_KEY"],
            custom_openai=True,
            timeout=request.wall_time_seconds,
            max_retries=0,
        )
        return Agent(
            role=role,
            goal=objective,
            backstory=system.role_prompt,
            llm=model,
            tools=task_tools,
            allow_delegation=False,
            max_iter=8,
            verbose=False,
        )

    contributors = []
    upstream = []
    if task.scenario == "parallel":
        for asset in task.inputs:
            reader = agent(f"Analyst for {asset.path}", "Analyze an assigned input", [read_tool])
            contributors.append(reader)
            upstream.append(
                Task(
                    description=f"{task.instruction}\nAnalyze only the input {asset.path}.",
                    expected_output="Structured findings with source identifiers.",
                    agent=reader,
                    async_execution=True,
                )
            )
    else:
        reader = agent("Preparation specialist", "Prepare source evidence for review", [read_tool])
        contributors.append(reader)
        preparation = (
            f"Produce the contents of {task.outputs[0].path} for the next role."
            if task.scenario == "handoff"
            else "Prepare verified data for the next role."
        )
        upstream.append(
            Task(
                description=(
                    f"{task.instruction}\n{preparation} Use the supplied tool to read: "
                    + ", ".join(asset.path for asset in task.inputs)
                    + ". Retry if the tool reports temporarily unavailable."
                ),
                expected_output=preparation,
                agent=reader,
            )
        )
    reviewer = agent(
        "Delivery reviewer", "Validate and submit the complete deliverables", [submit_tool]
    )
    final = Task(
        description=(
            f"{task.instruction}\nUse upstream context to assemble {names}. Submit the whole "
            "bundle through submit_artifacts. Retry if the tool reports temporarily unavailable."
        ),
        expected_output="A successful submission receipt after all requested files are submitted.",
        agent=reviewer,
        context=upstream,
    )
    crew = Crew(
        agents=[*contributors, reviewer],
        tasks=[*upstream, final],
        process=Process.sequential,
        memory=False,
        planning=False,
        cache=False,
        tracing=False,
        verbose=False,
    )
    try:
        output = crew.kickoff()
    except (
        APIConnectionError,
        AuthenticationError,
        InternalServerError,
        PermissionDeniedError,
        RateLimitError,
    ):
        raise TestbedError("The configured model endpoint failed during execution") from None
    reported = crew.usage_metrics
    ensure_json(
        attempt / "framework-log.json",
        {
            "framework": "crewai",
            "version": version,
            "model": profile.model,
            "tasks": [item.raw for item in output.tasks_output],
            "usage": reported.model_dump() if reported else None,
        },
    )
    if not reported or not reported.successful_requests:
        return Usage(
            source="framework",
            complete=False,
            real_model_requests=None,
            input_tokens=None,
            output_tokens=None,
            model_cost=None,
        )
    return Usage(
        source="framework",
        complete=False,
        real_model_requests=None,
        model_cost=None,
        observed_model_requests=reported.successful_requests,
        input_tokens=reported.prompt_tokens or None,
        output_tokens=reported.completion_tokens or None,
    )
