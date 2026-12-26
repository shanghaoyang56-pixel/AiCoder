"""What the first runs with a real model on Windows found (2026-12-26)."""
import io
import subprocess
import sys
from types import SimpleNamespace

import pytest

from aicoder.exec_io import ExecIO
from aicoder.harness.completion import DECLINE_MARKER, ends_with_decline, without_decline_marker
from aicoder.tools import shell_session
from aicoder.tools.handlers import run_shell_handler
from aicoder.tools.handlers.run_shell_handler import RunShellHandler
from aicoder.tools.result import ToolCall
from aicoder.tools.shell_session import ShellSession, cmd_cannot_run
from aicoder.workspace import baseline

MULTI_LINE = 'python -c "\nfrom calc import add\ntry:\n    print(add(2, 3))\nexcept ValueError as e:\n    print(e)\n"'


# -- cmd.exe ------------------------------------------------------------------


@pytest.mark.parametrize("command", [MULTI_LINE, 'python -c "print(1)', 'echo a\necho "b'])
def test_a_quote_left_open_at_the_end_of_a_line_is_refused(command):
    assert "one line" in cmd_cannot_run(command)


@pytest.mark.parametrize("command", [
    "dir", 'python -c "print(1)"', 'python -c "print(\\"a\\")"', 'echo "a"\necho "b"', "echo a\r\necho b",
])
def test_what_cmd_can_run_is_left_alone(command):
    assert cmd_cannot_run(command) == ""


def test_the_refused_command_never_starts(tmp_path, monkeypatch):
    def never(*_a, **_k):
        raise AssertionError("the command was started")

    monkeypatch.setattr(run_shell_handler, "ON_CMD", True)
    monkeypatch.setattr(run_shell_handler, "run_session_command", never)
    coder = SimpleNamespace(root=str(tmp_path), io=None)
    result = RunShellHandler().execute(ToolCall(name="run_shell", params={"command": MULTI_LINE}), coder)
    assert not result.success and "Not executed" in result.error
    assert result.effects == []   # nothing ran: no unknown change scope


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell syntax")
def test_elsewhere_a_multi_line_argument_works(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    coder = SimpleNamespace(root=str(tmp_path), io=None)
    command = MULTI_LINE.replace("python", sys.executable, 1)
    result = RunShellHandler().execute(ToolCall(name="run_shell", params={"command": command}), coder)
    assert result.success and "5" in result.output


@pytest.mark.parametrize("platform,script,code", [
    ("win32", "first.cmd\nsecond", 1), ("win32", "exit 0", 0), ("linux", "exec true", 0),
])
def test_zero_without_the_marker_is_no_success_on_cmd(platform, script, code, tmp_path, monkeypatch):
    monkeypatch.setattr(shell_session, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(shell_session, "_spawn", lambda *_a: subprocess.CompletedProcess([], 0, "partial", ""))
    result = shell_session._run_argv(script, 5, ShellSession(str(tmp_path)), str(tmp_path))
    assert result.exit_code == code and not result.marker_seen
    assert ("only in part" in result.stderr) == bool(code)


# -- caches -------------------------------------------------------------------


def test_caches_are_no_change_to_the_code(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    before = baseline.capture(str(tmp_path), [])
    for path in ("__pycache__/calc.cpython-312.pyc", "pkg/__pycache__/m.pyc", ".pytest_cache/README.md",
                 "calc.py", "pycache_notes.py"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("x")
    effects = baseline.shell_effects(before, baseline.recapture(str(tmp_path), before))
    assert sorted(e.path for e in effects) == ["calc.py", "pycache_notes.py"]


# -- the judge's marker -------------------------------------------------------


@pytest.mark.parametrize("reply,shown", [
    (DECLINE_MARKER, ""),
    (f"Here is the result.\n\n{DECLINE_MARKER}\n", "Here is the result."),
    (f"No change needed. {DECLINE_MARKER}", "No change needed."),
    (f"不需要改动。{DECLINE_MARKER}", "不需要改动。"),
    (f"不需要改动{DECLINE_MARKER}", "不需要改动"),
])
def test_the_marker_is_recognised_and_not_shown(reply, shown):
    assert ends_with_decline(reply)
    assert without_decline_marker(reply) == shown
    err = io.StringIO()
    ExecIO(out=io.StringIO(), err=err, json_lines=False).print_assistant_output(reply)
    assert err.getvalue().strip() == shown


@pytest.mark.parametrize("reply", [
    "", "Done.", f"{DECLINE_MARKER}\nActually, let me look around.", f"The marker is `{DECLINE_MARKER}`",
    f"MY_{DECLINE_MARKER}",
])
def test_anything_else_is_shown_as_it_is(reply):
    assert not ends_with_decline(reply)
    assert without_decline_marker(reply) == reply
