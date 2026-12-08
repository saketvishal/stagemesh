"""Is the installed `stagemesh` CLI behind the repo source? Say so, instead of letting an operator hit "invalid choice".

The installed runtime (the standalone tool environment, or a legacy `.stagemesh/tooling/venv`) is a copy that does not follow the checkout, so a command added to source is
missing from `stagemesh.exe` until it is reinstalled. This compares the command sets of the two and reports the difference, and says
which one the current process is running. Nothing here changes the install.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_BOOTSTRAP = "import sys; from stagemesh.cli import main; sys.exit(main(sys.argv[1:]))"
SOURCE_RUN = 'PYTHONPATH=src python -c "from stagemesh.cli import main; main()"'
_CHOICES = re.compile(r"\{([A-Za-z0-9_,\-]+)\}")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass
class RuntimeFreshness:
    running_from: str = ""
    running_from_source: bool = False
    installed_cli: str | None = None
    source_cli: str | None = None  # the source entry point the comparison used (src/stagemesh/cli.py)
    source_run: str = SOURCE_RUN  # how to run a command from source
    installed_commands: list[str] = field(default_factory=list)
    source_commands: list[str] = field(default_factory=list)
    missing_from_installed: list[str] = field(default_factory=list)
    stale: bool = False
    message: str = ""
    refresh_command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def installed_cli_path(project: Path) -> Path | None:
    """Find the default launcher when the process runs from source or has no associated launcher.

    A non-editable `.stagemesh/tooling/venv` is a leftover from before the standalone runtime; the project shim no longer points at it,
    so it must not win over the standalone runtime (it would stay stale however often the runtime is refreshed).
    """
    from .runtime_info import runtime_cli

    venv = project / ".stagemesh" / "tooling" / "venv"
    legacy = [c for c in (venv / "Scripts" / "stagemesh.exe", venv / "bin" / "stagemesh") if c.is_file()]
    editable = any(venv.glob("Lib/site-packages/__editable__*")) or any(venv.glob("lib/python*/site-packages/__editable__*"))
    if legacy and editable:
        return legacy[0]
    standalone = runtime_cli()
    if standalone.is_file():
        return standalone
    if legacy:
        return legacy[0]
    found = shutil.which("stagemesh")
    return Path(found) if found else None


def _running_cli_path(package_file: Path) -> Path | None:
    """Find the launcher from the Python environment that supplied the loaded StageMesh package."""
    libraries = (Path(sysconfig.get_path(kind)).resolve() for kind in ("purelib", "platlib"))
    if not any(package_file.is_relative_to(library) for library in libraries):
        return None
    launcher = Path(sysconfig.get_path("scripts")) / ("stagemesh.exe" if os.name == "nt" else "stagemesh")
    return launcher if launcher.is_file() else None


def _help_commands(argv: list[str], runner: Runner, env: dict[str, str] | None = None) -> list[str] | None:
    try:
        proc = runner(argv, capture_output=True, text=True, check=False, timeout=30, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    groups = _CHOICES.findall((proc.stdout or "") + (proc.stderr or ""))
    # argparse prints the subcommand list as `{a,b,c}`; an option metavar can also be braced, so take the longest group
    return sorted(max(groups, key=len).split(",")) if groups else None


def _catalog_commands(argv: list[str], runner: Runner, env: dict[str, str] | None = None) -> list[str] | None:
    """Prefer the stable machine catalog; retain help parsing for older installed CLIs."""
    try:
        proc = runner(
            [*argv, "--command-catalog-json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0:
        try:
            payload = json.loads(proc.stdout or "")
        except json.JSONDecodeError:
            payload = None
        commands = payload.get("commands") if isinstance(payload, dict) else None
        if isinstance(commands, list) and commands and all(isinstance(item, str) and item for item in commands):
            return sorted(set(commands))
    return _help_commands([*argv, "--help"], runner, env)


def _python_for(cli: Path) -> str:
    for name in ("python.exe", "python"):
        candidate = cli.parent / name
        if candidate.is_file():
            return str(candidate)
    return "python"


def check_runtime(project: Path, *, runner: Runner = subprocess.run, running_file: str | None = None) -> RuntimeFreshness:
    import stagemesh

    project = Path(project).resolve()
    src = project / "src"
    here = Path(running_file or stagemesh.__file__).resolve()
    result = RuntimeFreshness(running_from=str(here.parent), running_from_source=src.is_dir() and src in here.parents)
    if (src / "stagemesh" / "cli.py").is_file():
        result.source_cli = str(src / "stagemesh" / "cli.py")
    running_cli = _running_cli_path(here)
    cli = running_cli or installed_cli_path(project)
    if cli is not None:
        result.installed_cli = str(cli)
    if not (src / "stagemesh" / "cli.py").is_file():
        result.message = "no StageMesh source in this project to compare the install with"
        return result
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result.source_commands = _catalog_commands([sys.executable, "-c", _BOOTSTRAP], runner, env) or []
    if cli is None:
        result.message = "no installed `stagemesh` found; run from source: PYTHONPATH=src python -c \"from stagemesh.cli import main; main()\" ..."
        return result
    clean = {key: value for key, value in os.environ.items() if key.upper() not in ("PYTHONPATH", "PYTHONHOME")}
    installed = _catalog_commands([str(cli)], runner, clean)  # an inherited PYTHONPATH=src would make the install look current
    if installed is None or not result.source_commands:
        result.message = f"could not compare the installed CLI {cli} with source (help output unavailable)"
        return result
    result.installed_commands = installed
    result.missing_from_installed = sorted(set(result.source_commands) - set(installed))
    result.stale = bool(result.missing_from_installed)
    if not result.stale:
        result.message = f"installed CLI {cli} has every command in source"
        return result
    bootstrap = project / "scripts" / "bootstrap_stagemesh.py"
    from .runtime_info import runtime_cli

    if running_cli is not None and running_cli.resolve() != runtime_cli().resolve():
        result.refresh_command = f'uv pip install --python "{sys.executable}" --reinstall "{project}"'
    else:
        result.refresh_command = (
            f'python "{bootstrap}"' if bootstrap.is_file() else f'"{_python_for(cli)}" -m pip install --upgrade "{project}"'
        )
    using = (
        "this process is running from source, so it is not using the stale install"
        if result.running_from_source
        else f"this process is running from {result.running_from}, not from source"
    )
    result.message = (
        f"installed CLI {cli} is stale: it lacks {', '.join(result.missing_from_installed)} (present in source). {using}. "
        f"To run a missing command from source: {SOURCE_RUN} <command> ... "
        f"To refresh the install (not done automatically): {result.refresh_command}"
    )
    return result
