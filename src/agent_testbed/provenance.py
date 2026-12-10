"""Freeze and verify execution inputs without launching a runtime or a model."""

import hashlib
import importlib.metadata
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any

from agent_testbed.config import LoadedExperiment
from agent_testbed.contracts import ExperimentConfig
from agent_testbed.io import (
    TestbedError,
    canonical,
    contained_path,
    digest,
    identifier,
    read_bytes,
    read_json,
    sha256_file,
    write_json_new,
)

FROZEN = "provenance.json"


def _file(path: Path) -> dict[str, str]:
    location = path.absolute()
    try:
        with location.open("rb") as stream:
            if not location.is_file():
                raise OSError("not a regular file")
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as exc:
        raise TestbedError(f"Cannot fingerprint runtime file: {location}") from exc
    return {"path": str(location), "sha256": checksum}


def _tree(root: Path) -> dict[str, Any]:
    if not root.is_dir():
        raise TestbedError(f"Missing installed runtime: {root}")
    fingerprints = hashlib.sha256()
    files = 0
    for folder, dirs, entries in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted(dirs + entries):
            path = Path(folder) / name
            if path.is_symlink():
                kind, payload = "link", os.readlink(path)
            elif path.is_file():
                kind, payload = "file", _file(path)["sha256"]
            else:
                continue
            fingerprints.update(canonical([path.relative_to(root).as_posix(), kind, payload]))
            files += 1
    return {"path": str(root.absolute()), "sha256": fingerprints.hexdigest(), "entries": files}


def _python_metadata(python: Path) -> list[dict[str, str]]:
    # Preserve the venv launcher path so its installed packages can be located
    # even when the executable is a symlink to another Python installation.
    root = python.absolute().parent.parent
    candidates = [root / "pyvenv.cfg"]
    for site in sorted(root.glob("lib/python*/site-packages")):
        candidates.extend(sorted(site.glob("*.dist-info/METADATA")))
        candidates.extend(sorted(site.glob("*.dist-info/RECORD")))
    return [_file(path) for path in candidates if path.is_file()]


def _files(config: ExperimentConfig, directory: Path, system: str) -> dict[str, Path]:
    profile = config.system_profiles.get(system)
    if profile is None:
        return {}
    if profile.local_bb:
        local = profile.local_bb
        pi = directory / local.pi_install
        return {
            "binary": directory / local.binary,
            "extension": directory / local.extension,
            "pi_launcher": pi / "node_modules/.bin/pi",
            **{
                f"pi_{name}": pi / name
                for name in ("package.json", "package-lock.json")
                if (pi / name).is_file()
            },
        }
    if profile.adapter == "crewai":
        return {"python": directory / profile.python if profile.python else Path(sys.executable)}
    return {}


def _identity(loaded: LoadedExperiment, config_dir: Path) -> dict[str, Any]:
    runtime = {}
    for system in loaded.config.systems:
        profile = loaded.config.system_profiles.get(system)
        files = _files(loaded.config, config_dir, system)
        declaration: dict[str, Any] = {
            "adapter": profile.adapter if profile else "mock",
            "declared_version": profile.version if profile else None,
            "files": {label: _file(path) for label, path in files.items()},
        }
        if profile and profile.local_bb:
            declaration["pi_installation"] = _tree(
                config_dir / profile.local_bb.pi_install / "node_modules"
            )
        if "python" in files:
            declaration["installed_python_metadata"] = _python_metadata(files["python"])
        runtime[system] = declaration
    package_dir = Path(__file__).parent
    testbed_source = {p.name: _file(p)["sha256"] for p in sorted(package_dir.glob("*.py"))}
    return {
        "config_hash": loaded.fingerprint,
        "model": loaded.config.model_profile.model_dump() if loaded.config.model_profile else None,
        "execution": loaded.config.execution.model_dump(),
        "tasks": [task.spec.model_dump() for task in loaded.tasks],
        "grading": loaded.grading.model_dump(),
        "systems": runtime,
        "environment": {
            "python": platform.python_version(),
            "system": platform.system(),
            "architecture": platform.machine(),
            "agent_testbed": importlib.metadata.version("agent-testbed"),
            "inspect_ai": importlib.metadata.version("inspect-ai"),
            "testbed_source_sha256": digest(testbed_source),
        },
    }


def freeze_runtime(
    root: Path, experiment_id: str, loaded: LoadedExperiment, config_path: Path
) -> str:
    identity = _identity(loaded, config_path.resolve().parent)
    path = root / FROZEN
    write_json_new(
        path,
        {
            "schema_version": "1",
            "source": "frozen_at_start",
            "experiment_id": experiment_id,
            "identity": identity,
            "identity_sha256": digest(identity),
        },
    )
    return sha256_file(path)


def verify_runtime(root: Path, expected: str, loaded: LoadedExperiment, config_path: Path) -> None:
    path = root / FROZEN
    if sha256_file(path) != expected:
        raise TestbedError("Frozen execution provenance has changed")
    frozen = read_json(path)["identity"]
    present = _identity(loaded, config_path.resolve().parent)
    if present != frozen:
        changed = [
            name
            for name, previous in frozen["systems"].items()
            if present["systems"].get(name) != previous
        ]
        detail = ", ".join(changed) if changed else "testbed, environment, or experiment inputs"
        raise TestbedError(f"Resume runtime differs from frozen provenance ({detail})")


def verify_launch(root: Path, system: str, expected: str) -> None:
    path = root / FROZEN
    if sha256_file(path) != expected:
        raise TestbedError("Frozen execution provenance has changed")
    frozen = read_json(path)["identity"]["systems"][system]["files"]
    for label in ("binary", "extension", "python", "pi_launcher"):
        if label in frozen and _file(Path(frozen[label]["path"])) != frozen[label]:
            raise TestbedError(f"Runtime {label} changed before dispatch for {system}")


def historical_provenance(root: Path, build_hashes: Path | None) -> Path:
    """Attach contemporaneous hashes without fingerprinting today's files as history."""
    root = root.resolve()
    manifest = read_json(root / "experiment.json")
    if (root / FROZEN).is_file():
        if build_hashes:
            raise TestbedError("This experiment already contains frozen provenance")
        return root / FROZEN
    config = ExperimentConfig.model_validate(read_json(root / "config.resolved.json"))
    hashes: dict[str, str] = {}
    evidence_sha = None
    if build_hashes:
        raw = read_bytes(build_hashes)
        evidence_sha = hashlib.sha256(raw).hexdigest()
        for line in raw.decode().splitlines():
            if not line.strip():
                continue
            match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
            if not match:
                raise TestbedError("Expected a sha256sum record for each supplied historical file")
            name = str(Path(match[2]).resolve())
            if name in hashes and hashes[name] != match[1].lower():
                raise TestbedError(f"Conflicting historical digests for {name}")
            hashes[name] = match[1].lower()
    systems = {}
    for system in config.systems:
        profile = config.system_profiles.get(system)
        known = {
            label: {"path": str(path.absolute()), "sha256": hashes[str(path.resolve())]}
            for label, path in _files(config, Path.cwd(), system).items()
            if str(path.resolve()) in hashes
        }
        systems[system] = {
            "adapter": profile.adapter if profile else "mock",
            "declared_version": profile.version if profile else None,
            "files": known,
        }
    if build_hashes and not any(s["files"] for s in systems.values()):
        raise TestbedError("Historical build hashes match none of the configured runtime files")
    identity = {
        "config_hash": manifest["config_hash"],
        "model": config.model_profile.model_dump() if config.model_profile else None,
        "execution": config.execution.model_dump(),
        "systems": systems,
        "historical_build_evidence_sha256": evidence_sha,
    }
    path = root / "provenance" / identifier("identity") / "manifest.json"
    write_json_new(
        path,
        {
            "schema_version": "1",
            "source": "historical_build_evidence" if build_hashes else "historical_declarations",
            "experiment_id": manifest["experiment_id"],
            "identity": identity,
            "identity_sha256": digest(identity),
        },
    )
    return path


def load_report_provenance(
    root: Path, path: Path | None, experiment: dict[str, Any]
) -> tuple[Path, dict[str, Any]] | None:
    expected = experiment.get("provenance_sha256")
    if expected:
        if path is not None and path.resolve() != root / FROZEN:
            raise TestbedError("Cannot replace frozen execution provenance")
        path = root / FROZEN
        if sha256_file(path) != expected:
            raise TestbedError("Frozen execution provenance has changed")
    if path is None:
        return None
    # For historic experiments, only an imported record inside the experiment is accepted.
    if not expected:
        absolute = path.absolute()
        if not absolute.is_relative_to(root / "provenance"):
            raise TestbedError("Historical provenance must belong to this experiment")
        path = contained_path(root, absolute.relative_to(root).as_posix())
    value: dict[str, Any] = read_json(path)
    if (
        value["experiment_id"] != experiment["experiment_id"]
        or value["identity"]["config_hash"] != experiment["config_hash"]
        or digest(value["identity"]) != value["identity_sha256"]
    ):
        raise TestbedError("Execution provenance identity or integrity mismatch")
    return path, value
