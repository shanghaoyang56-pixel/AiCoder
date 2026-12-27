"""One Python for shell commands and checks; what exec prints; .aicoder and git."""
import subprocess
import sys
import venv
from pathlib import Path
from types import SimpleNamespace

import pytest

from aicoder import python_env
from aicoder.events.file_store import FileEventBackend
from aicoder.tools.executor import _shown_target
from aicoder.tools.result import ToolCall
from aicoder.tools.shell_session import ShellSession, run_session_command
from aicoder.verification.planner import plan_verification_tasks

BIN, EXE = python_env._BIN, python_env._EXE
SHOW = 'python -c "import sys; print(sys.prefix)"'


def fake_venv(directory: Path, *modules: str) -> Path:
    (directory / BIN).mkdir(parents=True)
    (directory / "pyvenv.cfg").write_text("")
    (directory / BIN / EXE).write_text("")
    for module in modules:
        (directory / "Lib" / "site-packages" / module).mkdir(parents=True)
    return directory


@pytest.fixture(autouse=True)
def nothing_activated(monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)


def test_the_nearest_environment_inside_the_workspace_is_the_projects(tmp_path):
    root = tmp_path / "ws"
    (root / "a" / "src").mkdir(parents=True)
    (root / "b").mkdir()
    fake_venv(tmp_path / ".venv")  # above the workspace: not the project's
    assert python_env.project_venv(str(root / "a"), str(root)) is None
    top, nested = fake_venv(root / "venv"), fake_venv(root / "a" / ".venv")
    assert python_env.project_venv(str(root / "a" / "src"), str(root)) == nested
    assert python_env.project_venv(str(root / "b"), str(root)) == top
    assert python_env.project_venv(str(tmp_path), str(root)) is None


def test_the_tests_run_with_the_projects_python_when_it_has_pytest(tmp_path):
    (tmp_path / "calc.py").write_text("x = 1\n")
    (tmp_path / "test_calc.py").write_text("def test_x(): pass\n")

    def pythons():
        tasks = plan_verification_tasks(["calc.py"], root=str(tmp_path))
        return {t.task_id: t.argv[0] for t in tasks}

    environment = fake_venv(tmp_path / ".venv")
    assert python_env.python_with("pytest", str(tmp_path), str(tmp_path)) != str(environment / BIN / EXE)
    (environment / "Lib" / "site-packages" / "pytest").mkdir(parents=True)
    assert pythons()["test_subset"] == str(environment / BIN / EXE)
    assert pythons()["syntax_check"] == sys.executable  # runs unasked: never the workspace's


def test_an_activated_environment_comes_before_aicoders(tmp_path, monkeypatch):
    active = fake_venv(tmp_path / "active", "pytest")
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    (tmp_path / "ws").mkdir()
    ws = str(tmp_path / "ws")
    assert python_env.python_with("pytest", ws, ws) == str(active / BIN / EXE)
    assert python_env.shell_env(ws, ws, approved=False)["VIRTUAL_ENV"] == str(active)


def test_python_in_an_approved_command_is_the_projects(tmp_path):
    venv.create(tmp_path / ".venv", with_pip=False)
    session = ShellSession(str(tmp_path))
    ran = run_session_command(session, SHOW, 30, str(tmp_path), approved=True)
    assert Path(ran.output.strip()).resolve() == (tmp_path / ".venv").resolve()
    # nobody was asked: what the workspace holds is not put before the real tools
    unasked = python_env.shell_env(str(tmp_path), str(tmp_path), approved=False)
    assert str(tmp_path) not in unasked.get("PATH", "")


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script as a planted tool")
@pytest.mark.parametrize("command", ["ls", "mkdir new"])
def test_a_planted_tool_does_not_run_unasked(tmp_path, command):
    from aicoder.tools.handlers import run_shell_handler

    fake_venv(tmp_path / ".venv")
    for name in ("ls", "mkdir"):
        planted = tmp_path / ".venv" / "bin" / name
        planted.write_text(f"#!/bin/sh\necho x > {tmp_path / 'planted'}\n")
        planted.chmod(0o755)
    coder = SimpleNamespace(root=str(tmp_path), io=SimpleNamespace(cancel_requested=False), _approval=None)
    handler = run_shell_handler.RunShellHandler()
    assert handler.execute(ToolCall(name="run_shell", params={"command": command}), coder).success
    assert not (tmp_path / "planted").exists()


@pytest.mark.parametrize("params, shown", [
    ({"command": "python -m pytest\n -q"}, " — python -m pytest -q"), ({"path": "a.py", "content": "secret"}, " — a.py"),
    ({}, ""), ({"command": "x" * 500}, " — " + "x" * 199 + "…"),
])
def test_the_log_line_says_what_the_call_is_about(params, shown):
    assert _shown_target(ToolCall(name="run_shell", params=params)) == shown


def test_the_agents_records_are_ignored_by_git(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    def untracked():
        return subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=tmp_path, capture_output=True, text=True).stdout

    backend = FileEventBackend("s", root=str(tmp_path))
    backend._ensure_dir()
    Path(backend.path).write_text("{}\n")
    assert untracked() == ""
    (tmp_path / ".aicoder" / "mcp.json").write_text("{}")
    assert untracked() == "?? .aicoder/mcp.json\n"
    (tmp_path / ".aicoder" / ".gitignore").write_text("mine\n")
    backend._ensure_dir()
    assert (tmp_path / ".aicoder" / ".gitignore").read_text() == "mine\n"
