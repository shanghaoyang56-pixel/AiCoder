"""Run a command so that nothing it started outlives it.

``subprocess.run(timeout=...)`` kills only the process it started.  The
children go on running, and on Windows the call then waits for them, because
they hold the output pipes.  Shell commands and verification checks both run
through :func:`run_tree` instead.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable


class CommandCancelled(Exception):
    """The user cancelled the run while a command was running."""


def kill_tree(proc: subprocess.Popen) -> None:
    """End *proc* and everything it started — killing only the outer
    process (a shell, a launcher, Maven) leaves the real work running."""
    if sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=10)
    else:
        # The child leads its own process group (start_new_session)
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def run_tree(
    argv: list[str], timeout: float, should_stop: Callable[[], bool] | None = None, **kwargs,
) -> subprocess.CompletedProcess:
    """``subprocess.run`` with captured output, whose end is the end of the
    whole process tree, and which can be stopped while it runs.

    Raises ``subprocess.TimeoutExpired`` when *timeout* (seconds) is over and
    :class:`CommandCancelled` when *should_stop* says so."""
    kwargs["start_new_session"] = True  # its own group on POSIX; ignored on Windows
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            try:
                out, err = proc.communicate(timeout=max(0.0, min(0.2, left)))
                return subprocess.CompletedProcess(argv, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                if should_stop is not None and should_stop():
                    raise CommandCancelled("cancelled by the user") from None
                if time.monotonic() < deadline:
                    continue
            kill_tree(proc)
            out = err = ""
            with contextlib.suppress(subprocess.TimeoutExpired):  # what it had printed
                out, err = proc.communicate(timeout=5)
            raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)
    except subprocess.TimeoutExpired:
        raise  # already ended above
    except BaseException:
        kill_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        raise
