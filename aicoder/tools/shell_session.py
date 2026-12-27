"""Persistent shell session — cwd survives across run_shell calls.

Design: NO long-lived shell process. Long-lived pipes are fragile on
Windows (encoding, zombie processes, unkillable readers) and complicate
timeouts. Instead each command still runs in its own subprocess, but:

  1. the session cwd is restored before the command, and
  2. a marker line appended after the command reports the resulting cwd
     and the command's real exit code back to the session.

Because commands execute through the shell, compound commands (`&&`),
pipes, redirects, and `cd` itself all work — which the previous
shlex-split, no-shell execution did not support.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable

from ..python_env import shell_env
from ..process_tree import CommandCancelled, run_tree  # noqa: F401 - CommandCancelled is re-exported

MARKER = "__AICODER_STATE__"
_MARKER_RE = re.compile(re.escape(MARKER) + r"(.+?)__(\d+)\s*$")


class ShellSession:
    """Per-coder shell state. Lives on ``coder._shell_session``."""

    def __init__(self, root: str):
        self.root = root
        self.cwd: str = root
        self.interrupted = threading.Event()  # Ctrl+C: end the running command
        self.commands_run: int = 0

    # -- command construction ------------------------------------------------

    def wrap(self, command: str) -> str:
        """Wrap *command* so it reports cwd + exit code back to the session.

        The session cwd itself is applied via the subprocess ``cwd`` kwarg
        (see run_session_command) — embedding ``cd "<path>"`` in the
        script does not survive Windows argument quoting.
        """
        if sys.platform == "win32":
            return self._wrap_win(command)
        return self._wrap_posix(command)

    def _wrap_posix(self, command: str) -> str:
        # The command and the marker share one subshell: a `cd` in the
        # command is to be seen by the `pwd` that reports where the session
        # now is. (With the subshell around the command alone, the `pwd`
        # outside it always named the old directory, so the cwd never moved
        # on — Linux CI, 2026-12-24.) The subshell stays, so that an `exit`
        # or `set -e` in the command cannot take the marker with it.
        return (
            f"(\n{command}\n"
            f"__ec=$?\n"
            f'printf \'{MARKER}%s__%s\\n\' "$(pwd)" "$__ec"\n'
            f")\n"
        )

    def _wrap_win(self, command: str) -> str:
        # Single line: cmd /c mangles multi-line quoted arguments. /v:on
        # (passed by _spawn) enables delayed expansion so !CD! /
        # !ERRORLEVEL! reflect the user command rather than parse-time
        # values. No parentheses wrapper — user commands may contain
        # unbalanced parens. No quotes anywhere in this script: embedded
        # quotes get mangled by Windows argv quoting.
        return f"{command} & echo {MARKER}!CD!__!ERRORLEVEL!"

    # -- result parsing ------------------------------------------------------

    def capture(self, stdout: str) -> tuple[str, int | None, str | None]:
        """Split raw stdout into (command_output, exit_code, new_cwd).

        Returns exit_code None when no marker is present (timeout / kill /
        shell crash) — callers should treat that as a failed run.
        """
        if not stdout:
            return "", None, None
        lines = stdout.splitlines()
        for i in range(len(lines) - 1, -1, -1):
            m = _MARKER_RE.search(lines[i])
            if m:
                new_cwd = m.group(1).strip()
                exit_code = int(m.group(2))
                output = "\n".join(lines[:i]).rstrip("\n")
                self.commands_run += 1
                if new_cwd and os.path.isabs(new_cwd) and new_cwd != self.cwd:
                    self.cwd = new_cwd
                return output, exit_code, new_cwd
        return stdout, None, None


def _sh_quote(path: str) -> str:
    """POSIX single-quote a path (handles embedded quotes)."""
    return "'" + path.replace("'", "'\\''") + "'"


def build_shell_args(wrapped: str) -> list[str]:
    """Full argv for the wrapped command, per platform."""
    if sys.platform == "win32":
        return ["cmd", "/v:on", "/c", wrapped]
    return ["/bin/sh", "-c", wrapped]


def sanitize_env(env: dict | None = None) -> dict:
    """Copy of the environment with secret-looking variables removed.

    Keeps the child from re-using the parent's API keys — the model told
    what the child prints, and nothing legitimate needs the parent's keys.
    """
    out = dict(env if env is not None else os.environ)
    for key in list(out.keys()):
        upper = key.upper()
        if any(kw in upper for kw in ("SECRET", "TOKEN", "PASSWORD", "PRIVATE_KEY", "API_KEY")):
            if not key.endswith("_PUBLIC"):
                del out[key]
    return out


class SessionCommandResult:
    """Outcome of one session command, with the marker line parsed out."""

    def __init__(self, output: str, stderr: str, exit_code: int, marker_seen: bool):
        self.output = output
        self.stderr = stderr
        self.exit_code = exit_code
        self.marker_seen = marker_seen


def session_cwd(coder) -> str | None:
    """Where *coder*'s next shell command will run; None before the first one
    (the workspace root)."""
    session = getattr(coder, "_shell_session", None)
    return session.cwd if isinstance(session, ShellSession) else None


def cmd_cannot_run(command: str) -> str:
    """Why cmd.exe would tear *command* apart ("" when it would not).

    cmd reads a script line by line and ends every quoted text with the line.
    The first line of a multi-line ``python -c "..."`` runs with nothing in
    it, the others as commands of their own, and the open quote swallows the
    marker that reports the exit code.
    """
    if all(line.count('"') % 2 == 0 for line in command.splitlines()):
        return ""
    return (
        "Not executed: on Windows a quoted argument cannot contain a line break, and every line needs "
        "its closing double quote. Put the code in one line, or write it to a file and run that file."
    )


def run_session_command(
    session: ShellSession,
    command: str,
    timeout: float,
    fallback_cwd: str,
    should_stop: Callable[[], bool] | None = None,
    approved: bool = False,
) -> SessionCommandResult:
    """Execute one command in the session and update the session cwd.

    Runs through the platform shell (compound commands, pipes, redirects
    and ``cd`` all work). The session cwd is applied via the subprocess
    cwd kwarg; the state marker the wrapper appends reports the command's
    real exit code and the resulting working directory back to the
    session.

    When *timeout* is over (``subprocess.TimeoutExpired``) or *should_stop*
    says so (:class:`CommandCancelled`), the command is ended together with
    every process it started.

    ``python`` in the command is the one the checks use (``python_env``);
    the workspace's own only when the command was *approved*, not when it
    ran by itself.
    """
    session.interrupted.clear()

    def stop() -> bool:
        return session.interrupted.is_set() or (should_stop is not None and should_stop())

    return _run_argv(session.wrap(command), timeout, session, fallback_cwd, stop, shell_env(session.cwd, session.root, approved=approved))


def _run_argv(
    script: str,
    timeout: float,
    session: ShellSession,
    fallback_cwd: str,
    should_stop: Callable[[], bool] | None = None,
    env: dict[str, str] | None = None,
) -> SessionCommandResult:
    """Run a prepared shell script and decode the session state marker."""
    # Opt-in filesystem sandbox (bwrap / sandbox-exec where available)
    argv = None
    cleanup = None
    if sys.platform != "win32":
        try:
            from .fs_sandbox import wrap_for_platform
            from .sandbox import default_write_allowlist, load_sandbox_config

            _cfg = load_sandbox_config()
            if _cfg.enabled and _cfg.filesystem:
                wrapped = wrap_for_platform(
                    script, _cfg,
                    _cfg.write_allowlist or default_write_allowlist(fallback_cwd),
                )
                if wrapped is not None:
                    argv, cleanup = wrapped
        except Exception:
            pass  # sandbox detection must never break command execution
    try:
        if argv is not None:
            proc = _spawn_wrapped(argv, timeout, session.cwd, should_stop, env)
        else:
            proc = _spawn(script, timeout, session.cwd, should_stop, env)
    except (FileNotFoundError, NotADirectoryError, OSError):
        # Session cwd vanished (deleted directory) — restart at the root.
        session.cwd = fallback_cwd
        if argv is not None:
            proc = _spawn_wrapped(argv, timeout, fallback_cwd, should_stop, env)
        else:
            proc = _spawn(script, timeout, fallback_cwd, should_stop, env)
    finally:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:
                pass

    # Sandbox-lite: Windows Job Object caps (memory/processes/kill-on-close)
    if sys.platform == "win32":
        try:
            from .sandbox import attach_windows_job, load_sandbox_config
            attach_windows_job(proc, load_sandbox_config())
        except Exception:
            pass
    output, exit_code, _cwd = session.capture(proc.stdout or "")
    if exit_code is None:
        # Marker missing — the shell itself died (OOM / hard kill).
        code, stderr = proc.returncode, proc.stderr or ""
        if sys.platform == "win32" and code == 0 and not re.search(r"\bexit\b", script, re.IGNORECASE):
            # cmd's own 0 says nothing about a command it never got through
            code = 1
            stderr += "\n[the shell ended before the command reported its exit code; it may have run only in part]"
        return SessionCommandResult(
            output=proc.stdout or "",
            stderr=stderr,
            exit_code=code,
            marker_seen=False,
        )
    return SessionCommandResult(
        output=output,
        stderr=proc.stderr or "",
        exit_code=exit_code,
        marker_seen=True,
    )


def _spawn(script: str, timeout: float, cwd: str, should_stop: Callable[[], bool] | None = None,
           env: dict[str, str] | None = None):
    """Spawn one shell process in its own process group with a scrubbed env.

    The env scrub drops secret-looking variables so the child cannot reuse
    the parent's API keys; the process group makes hard timeout kills
    clean on both platforms. Child output is always decoded as UTF-8 with
    replacement — on Chinese Windows the console codepage is GBK, so the
    Windows script switches the child to UTF-8 first (chcp 65001).
    """
    kwargs = {
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": cwd,
        "env": {**sanitize_env(), **(env or {})},
        # never the backend's own stdin: in --serve mode that is a pipe with
        # a read pending on it, and a child inheriting it hangs on Windows
        "stdin": subprocess.DEVNULL,
    }
    # Sandbox-lite: POSIX rlimits applied in the child before exec
    from .sandbox import load_sandbox_config, make_posix_preexec

    _preexec = make_posix_preexec(load_sandbox_config())
    if _preexec is not None:
        kwargs["preexec_fn"] = _preexec
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        # User commands may contain double quotes, which Windows argv
        # passing mangles — so the script goes through a temp .cmd file
        # (single quoted path is the well-behaved case). chcp switches
        # the child to UTF-8 (Chinese Windows defaults to GBK).
        import tempfile

        fd, script_path = tempfile.mkstemp(suffix=".aicoder.cmd")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\r\n") as f:
                f.write("@echo off\r\nchcp 65001>nul\r\n" + script + "\r\n")
            return run_tree(
                ["cmd", "/v:on", "/c", script_path], timeout, should_stop, **kwargs
            )
        finally:
            try:
                os.unlink(script_path)
            except OSError:
                pass
    return run_tree(["/bin/sh", "-c", script], timeout, should_stop, **kwargs)


def _spawn_wrapped(
    argv: list[str], timeout: float, cwd: str, should_stop: Callable[[], bool] | None = None,
    env: dict[str, str] | None = None,
):
    """Run a pre-built sandbox argv (bwrap / sandbox-exec wrappers).

    Only the two known wrapper prefixes are executed; anything else fails
    closed rather than running an unvalidated argv.
    """
    kwargs = {
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": cwd,
        "env": {**sanitize_env(), **(env or {})},
    }
    if argv[:1] == ["bwrap"]:
        return run_tree(["bwrap", *argv[1:]], timeout, should_stop, **kwargs)
    if argv[:1] == ["/usr/bin/sandbox-exec"]:
        return run_tree(["/usr/bin/sandbox-exec", *argv[1:]], timeout, should_stop, **kwargs)
    raise ValueError(f"refusing to run unknown sandbox wrapper: {argv[:1]}")
