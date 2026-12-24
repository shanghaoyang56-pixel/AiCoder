"""How long a shell command may run, and what is left of it afterwards."""
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from aicoder.tools.executor import ToolCoordinator, ToolExecutor
from aicoder.tools.handlers import run_shell_handler
from aicoder.tools.handlers.run_shell_handler import RunShellHandler
from aicoder.tools.result import ToolCall

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell syntax")


class _IO:
    cancel_requested = False

    def tool_output(self, *_a, **_k): ...
    def tool_error(self, *_a, **_k): ...

    def confirm_ask(self, *_a, **_k):
        return True


@pytest.fixture
def shell(tmp_path):
    coordinator = ToolCoordinator()
    coordinator.register(RunShellHandler())
    coder = SimpleNamespace(root=str(tmp_path), io=_IO())
    executor = ToolExecutor(coordinator, coder)

    def run(command, **params):
        call = ToolCall(name="run_shell", params={"command": command, **params})
        return executor.execute(call, skip_permission=True)

    run.coder, run.root = coder, tmp_path
    return run


@pytest.mark.parametrize("command,requested,limit", [
    ("echo hi", "", 30),
    ("pytest -q", "", 300),
    ("npm install", "", 300),
    ("mvn -B -f server/pom.xml test", "", 300),
    ("./mvnw.cmd -B verify", "", 300),
    ("pytest -q", "45", 45),
    ("echo hi", 120, 120),
    ("echo hi", "9999", 600),
    ("echo hi", "0", 30),
    ("echo hi", "-5", 30),
    ("echo hi", "nan", 30),
    ("echo hi", "soon", 30),
])
def test_time_limit(command, requested, limit):
    assert RunShellHandler._time_limit(command, requested) == limit


@posix
def test_a_long_command_outlives_the_ordinary_limit(shell, monkeypatch):
    """The executor used the ordinary limit for every command."""
    monkeypatch.setattr(run_shell_handler, "DEFAULT_TIMEOUT", 0.3)
    assert "timed out" in shell("sleep 1; echo end").error
    result = shell("sleep 1; echo end # pytest")
    assert result.success, result.error
    assert "end" in result.output


@posix
def test_a_timeout_ends_every_process_and_runs_once(shell):
    started = time.monotonic()
    result = shell("echo run >> runs; (sleep 1.5; touch late) & echo partial; sleep 30", timeout="0.5")
    assert time.monotonic() - started < 5
    assert not result.success
    assert "timed out" in result.error and "partial" in result.error
    assert result.effects  # it may have changed files: the run must know
    time.sleep(1.5)
    assert not (shell.root / "late").exists()
    assert (shell.root / "runs").read_text().split() == ["run"]


@posix
def test_a_failure_that_mentions_a_timeout_is_not_run_again(shell):
    result = shell("echo run >> runs; echo OSError: connection timeout; exit 1")
    assert not result.success
    assert (shell.root / "runs").read_text().split() == ["run"]


@posix
def test_cancelling_the_run_stops_the_command(shell):
    timer = threading.Timer(0.4, lambda: setattr(shell.coder.io, "cancel_requested", True))
    timer.start()
    started = time.monotonic()
    result = shell("sleep 30")
    assert time.monotonic() - started < 5
    assert "cancelled" in result.error


@posix
def test_ctrl_c_stops_the_command(shell):
    """The interrupt reaches the main thread; the command runs in another."""
    import signal

    timer = threading.Timer(0.4, lambda: os.kill(os.getpid(), signal.SIGINT))
    timer.start()
    with pytest.raises(KeyboardInterrupt):
        shell("sleep 1.5; touch late")
    time.sleep(1.8)
    assert not (shell.root / "late").exists()


@posix
def test_a_warning_may_be_answered_slowly(shell, monkeypatch):
    monkeypatch.setattr(run_shell_handler, "DEFAULT_TIMEOUT", 0.5)
    (shell.root / "junk").write_text("x")
    shell.coder.io.confirm_ask = lambda *_a, **_k: time.sleep(1) or True
    result = shell("rm -f junk")
    assert result.success, result.error
    assert not (shell.root / "junk").exists()
