"""Offline-first CLI for fixture runs and explicit framework probes."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import ValidationError

from agent_testbed.config import load_experiment
from agent_testbed.io import TestbedError

app = typer.Typer(no_args_is_help=True, help="Independent evaluations of Agent frameworks.")
ConfigPath = Annotated[Path, typer.Argument(exists=True, file_okay=True, dir_okay=False)]
ExperimentPath = Annotated[Path, typer.Argument(exists=True, file_okay=False, dir_okay=True)]


def _perform(action: Callable[[], Any]) -> None:
    try:
        result = action()
    except (TestbedError, ValidationError, OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command()
def validate(config: ConfigPath) -> None:
    """Validate local configuration, hashes, schemas and grading coverage; no model calls."""
    _perform(lambda: {"valid": True, **load_experiment(config).summary()})


@app.command("dry-run")
def dry_run(config: ConfigPath) -> None:
    """Expand the matrix without starting Inspect or creating experiment output."""

    def action() -> dict[str, Any]:
        loaded = load_experiment(config)
        return {
            **loaded.summary(),
            "runs": [run.model_dump() for run in loaded.matrix("dry-run")],
        }

    _perform(action)


@app.command()
def run(
    config: ConfigPath,
    output: Annotated[Path, typer.Option(help="Root directory for new experiment IDs")] = Path(
        "output"
    ),
    no_score: Annotated[bool, typer.Option(help="Defer independent grading")] = False,
    allow_model: Annotated[bool, typer.Option(help="Allow the configured model endpoint")] = False,
) -> None:
    """Run an experiment, then write scores and a report."""
    from agent_testbed.controller import run_experiment
    from agent_testbed.reports import report_experiment

    def action() -> dict[str, str]:
        root = run_experiment(config, output, score=not no_score, allow_model=allow_model)
        report = report_experiment(root)
        return {"experiment": str(root), "report": str(report / "summary.md")}

    _perform(action)


@app.command()
def status(experiment: ExperimentPath) -> None:
    """Inspect durable execution state and resource cleanup status."""
    from agent_testbed.controller import experiment_status

    _perform(lambda: experiment_status(experiment))


@app.command()
def pause(experiment: ExperimentPath) -> None:
    """Stop dispatching new runs; the active local worker may finish."""
    from agent_testbed.controller import pause_experiment

    _perform(lambda: pause_experiment(experiment))


@app.command()
def cancel(experiment: ExperimentPath) -> None:
    """Request cancellation; the active local worker is terminated by its controller."""
    from agent_testbed.controller import cancel_experiment

    _perform(lambda: cancel_experiment(experiment))


@app.command()
def resume(
    experiment: ExperimentPath,
    config: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    no_score: Annotated[bool, typer.Option(help="Defer independent grading")] = False,
    allow_model: Annotated[bool, typer.Option(help="Allow the configured model endpoint")] = False,
) -> None:
    """Reconcile dead workers and continue queued runs without duplicating live work."""
    from agent_testbed.controller import resume_experiment
    from agent_testbed.reports import report_experiment

    def action() -> dict[str, str]:
        root = resume_experiment(experiment, config, score=not no_score, allow_model=allow_model)
        report = report_experiment(root)
        return {"experiment": str(root), "report": str(report / "summary.md")}

    _perform(action)


@app.command()
def score(
    experiment: ExperimentPath,
    grading: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
) -> None:
    """Append a new deterministic scoring batch without running the Agent."""
    from agent_testbed.grading import score_experiment

    _perform(
        lambda: {"score_batch": str(score_experiment(experiment.resolve(), grading.resolve()))}
    )


@app.command()
def report(
    experiment: ExperimentPath,
    score_batch: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    observations: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    provenance: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
) -> None:
    """Create a new report that pins a scoring batch (latest batch by default)."""
    from agent_testbed.reports import report_experiment

    _perform(
        lambda: {
            "report": str(
                report_experiment(
                    experiment, score_batch, observations=observations, provenance=provenance
                )
                / "summary.md"
            )
        }
    )


@app.command()
def observe(
    experiment: ExperimentPath,
    model_audit: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
) -> None:
    """Import a recorded model gateway journal and produce an offline report."""
    from agent_testbed.observations import import_observations
    from agent_testbed.reports import report_experiment

    def action() -> dict[str, str]:
        manifest = import_observations(experiment, model_audit)
        report_root = report_experiment(experiment, observations=manifest)
        return {"observations": str(manifest), "report": str(report_root / "summary.md")}

    _perform(action)


@app.command("provenance")
def provenance_command(
    experiment: ExperimentPath,
    build_hashes: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
) -> None:
    """Read frozen provenance or attach contemporaneous hashes to a historical experiment."""
    from agent_testbed.provenance import historical_provenance

    _perform(lambda: {"provenance": str(historical_provenance(experiment, build_hashes))})


@app.command()
def compare(
    left: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    right: Annotated[Path | None, typer.Argument(exists=True, dir_okay=False)] = None,
    *,
    left_system: Annotated[str, typer.Option()],
    right_system: Annotated[str, typer.Option()],
    output: Annotated[Path, typer.Option()] = Path("output/comparisons"),
) -> None:
    """Compare two systems from one report or from two frozen reports."""
    from agent_testbed.comparison import compare as paired_compare

    def action() -> dict[str, str]:
        root = paired_compare(left, right or left, left_system, right_system, output)
        return {"comparison": str(root), "report": str(root / "summary.md")}

    _perform(action)


if __name__ == "__main__":
    app()
