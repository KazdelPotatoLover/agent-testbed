"""Dedicated Linux namespace launcher. No host fallback or privileged Docker access."""

import os
import shutil
import sys
from pathlib import Path

from agent_testbed.io import TestbedError


def bubblewrap_command(
    command: list[str], attempt: Path, environment: dict[str, str]
) -> tuple[list[str], dict[str, str]]:
    """Expose runtime, read-only source/input/request, and just one writable attempt."""
    executable = shutil.which("bwrap")
    if sys.platform != "linux" or not executable:
        raise TestbedError("bubblewrap requires Linux and a trusted bwrap executable")
    attempt = attempt.resolve()
    if not (attempt / "request.json").is_file() or not (attempt / "work" / "inputs").is_dir():
        raise TestbedError("Sandbox request and public inputs must be staged before launch")
    source = Path(__file__).resolve().parent
    venv = Path(sys.prefix).resolve()
    runtime = Path(sys.base_prefix).resolve()
    # Read-only mounts contain executable code/libraries, not the repository or host home.
    mounts = [
        (Path("/usr/bin"), Path("/usr/bin")),
        (Path("/usr/lib"), Path("/usr/lib")),
        (Path("/lib"), Path("/lib")),
        (Path("/lib64"), Path("/lib64")),
        (venv, venv),
        (runtime, runtime),
        (source, Path("/app/agent_testbed")),
    ]
    args = [
        executable,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    bound: set[Path] = set()
    for host, guest in mounts:
        if guest in bound or not host.exists():
            continue
        args += ["--ro-bind", str(host), str(guest)]
        bound.add(guest)
    args += [
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/etc",
        "--dir",
        "/run",
        "--bind",
        str(attempt),
        str(attempt),
        "--ro-bind",
        str(attempt / "request.json"),
        str(attempt / "request.json"),
        "--ro-bind",
        str(attempt / "work" / "inputs"),
        str(attempt / "work" / "inputs"),
        "--chdir",
        str(attempt / "work"),
    ]
    site_packages = (
        venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    )
    clean = {
        **environment,
        "PYTHONPATH": f"/app:{site_packages}",
        "PYTHONHOME": str(runtime),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": "/tmp",
    }
    for key, value in clean.items():
        args += ["--setenv", key, value]
    args += ["--", str(Path(command[0]).resolve()), *command[1:]]
    # No provider credentials, sockets, Docker context or parent PYTHONPATH reach bwrap itself.
    return args, {"PATH": os.defpath, "LANG": "C.UTF-8"}
