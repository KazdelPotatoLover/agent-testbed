from pathlib import Path

import pytest
import yaml

from agent_testbed import controller
from agent_testbed.io import TestbedError, read_json
from agent_testbed.provenance import FROZEN, historical_provenance

BASE = Path(__file__).resolve().parents[1] / "experiments/smoke-benchmark.yaml"


@pytest.fixture
def candidate(tmp_path):
    config = yaml.safe_load(BASE.read_text())
    for field in ("suite", "grading"):
        config[field] = str((BASE.parent / config[field]).resolve())
    config.update(
        systems=["bb"],
        system_profiles={
            "bb": {
                "adapter": "bb-local",
                "version": "ff5d9e4",
                "coordination": "concerto",
                "local_bb": {"binary": "bb", "extension": "extension.ts", "pi_install": "pi"},
            }
        },
        execution={"mode": "live-benchmark", "wall_time_seconds": 180},
        limits={"real_model_requests": None, "experiment_total_tokens": None},
        model_profile={
            "model": "fixture",
            "api_key_env": "FIXTURE_MODEL_KEY",
            "base_url": "http://127.0.0.1:8/v1",
        },
    )
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config))
    binary = tmp_path / "bb"
    binary.write_bytes(b"build A ff5d9e4")
    (tmp_path / "extension.ts").write_text("extension")
    launcher = tmp_path / "pi/node_modules/.bin/pi"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("pi launcher")
    (launcher.parent.parent / "payload.js").write_text("installed dependency")
    (tmp_path / "pi/package-lock.json").write_text("{}")
    return path, binary


def test_resume_refuses_same_version_rebuilt_binary(candidate, tmp_path, monkeypatch):
    config, binary = candidate
    monkeypatch.setenv("FIXTURE_MODEL_KEY", "stub-no-model")
    monkeypatch.setattr(controller, "_drive", lambda *args: None)
    experiment = controller.run_experiment(config, tmp_path / "out", score=False, allow_model=True)
    before = read_json(experiment / FROZEN)
    assert before["identity"]["systems"]["bb"]["declared_version"] == "ff5d9e4"
    assert before["identity"]["execution"]["wall_time_seconds"] == 180
    controller.resume_experiment(experiment, score=False, allow_model=True)
    binary.write_bytes(b"build B ff5d9e4")
    with pytest.raises(TestbedError, match="Resume runtime differs.*bb"):
        controller.resume_experiment(experiment, score=False, allow_model=True)
    assert read_json(experiment / FROZEN) == before


def test_historical_identity_does_not_invent_a_digest(candidate, tmp_path, monkeypatch):
    from json import dumps

    config_file, binary = candidate
    historical = tmp_path / "historical"
    historical.mkdir()
    (historical / "experiment.json").write_text(
        dumps({"experiment_id": "exp-historical", "config_hash": "saved-hash"})
    )
    (historical / "config.resolved.json").write_text(dumps(yaml.safe_load(config_file.read_text())))
    monkeypatch.chdir(tmp_path)
    unverified = read_json(historical_provenance(historical, None))
    assert unverified["identity"]["systems"]["bb"]["files"] == {}
    saved = tmp_path / "old.sha256"
    saved.write_text(f"{'a' * 64}  bb\n")
    binary.unlink()
    historical_build = read_json(historical_provenance(historical, saved))
    assert historical_build["source"] == "historical_build_evidence"
    assert historical_build["identity"]["systems"]["bb"]["files"]["binary"]["sha256"] == "a" * 64
