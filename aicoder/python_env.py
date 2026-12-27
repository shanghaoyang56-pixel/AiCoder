"""Which Python the project uses: one answer for shell commands and for checks.

They used to differ. Checks ran with the interpreter AiCoder runs with, while
``python`` in a shell command was whatever PATH named — on a machine whose
system Python has no pytest the model found "no pytest" where the checks had
just run it.

The order: the project's own virtual environment (``.venv`` / ``venv``, from
the directory at hand up to the workspace root), the one the user activated,
the one AiCoder is installed in. Nothing here runs an interpreter.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_BIN = "Scripts" if sys.platform == "win32" else "bin"
_EXE = "python.exe" if sys.platform == "win32" else "python"


def _is_venv(directory: Path) -> bool:
    return (directory / "pyvenv.cfg").is_file() and (directory / _BIN / _EXE).is_file()


def project_venv(start: str, root: str) -> Path | None:
    """The workspace's own virtual environment that *start* belongs to."""
    top, here = Path(root).resolve(), Path(start).resolve()
    if here != top and top not in here.parents:
        return None
    for directory in (here, *here.parents):
        for name in (".venv", "venv"):
            if _is_venv(directory / name):
                return directory / name
        if directory == top:
            break
    return None


def _trusted_venv() -> Path | None:
    """The activated environment, else AiCoder's own; not workspace content."""
    active = os.environ.get("VIRTUAL_ENV", "")
    if active and _is_venv(Path(active)):
        return Path(active)
    return Path(sys.prefix) if sys.prefix != sys.base_prefix else None


def python_with(module: str, start: str, root: str) -> str:
    """The interpreter to run ``python -m module`` with for the project at
    *start*; the one AiCoder runs with when the project's has no *module*."""
    for venv in (project_venv(start, root), _trusted_venv()):
        if venv is None:
            continue
        packages = [venv / "Lib" / "site-packages", *venv.glob("lib/python*/site-packages")]
        if any((p / module).is_dir() or (p / f"{module}.py").is_file() for p in packages):
            return str(venv / _BIN / _EXE)
    return sys.executable or "python"


def shell_env(cwd: str, root: str, *, approved: bool) -> dict[str, str]:
    """The variables that make ``python`` in a shell command the project's.

    Only an *approved* command gets the workspace's own environment: its
    ``bin`` directory is workspace content, and putting it first on PATH would
    let a planted ``ls`` or ``git`` run in place of the real one through a
    command nobody was asked about.
    """
    venv = (project_venv(cwd, root) if approved else None) or _trusted_venv()
    if venv is None:
        return {}
    path = os.environ.get("PATH", "")
    return {"VIRTUAL_ENV": str(venv), "PATH": str(venv / _BIN) + (os.pathsep + path if path else "")}
