"""Verification runner — execute verification tasks and collect results.

Runs each selected task as a subprocess, enforces timeout, and returns
structured VerificationRound results.  Never raises into the caller;
failures are captured as VerificationResult(status="error").

W1 / H03: a task is executed from its ``argv`` in its ``cwd`` — never as a
string command through a shell.  Paths with spaces or shell metacharacters
are therefore single, exact arguments.  Before anything is spawned the
runner checks that the interpreter / tool and the working directory exist,
and records a reason instead of a confusing non-zero exit when they do not.

W3 / H09: the check runs in the PROJECT that owns the changed files, so

  * a relative ``argv[0]`` that names a file (``mvnw.cmd``, a project's own
    ``tsc``) is resolved against the task's ``cwd``, not AiCoder's own;
  * the preflight also asks for the tool's ``needs`` (files relative to
    cwd) and its runtime (the JDK for Maven) — "not installed" is an
    environment error, never a failing check that the model should repair;
  * the complete output is kept in a log under the agent state directory,
    and what a failed run said is read into structured ``failures``
    (verification/report).
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from ..process_tree import CommandCancelled, run_tree
from . import report
from .types import VerificationResult, VerificationRound, VerificationTask

#: The most output kept in memory and in a check log, per check.  What
#: matters in a failed run is at the end, so the TAIL is kept.
MAX_OUTPUT = 1_000_000


def run_verification_tasks(
    tasks: list[VerificationTask],
    root: str = ".",
    changed_files: list[str] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> VerificationRound:
    """Execute verification tasks sequentially and return aggregated results.

    Args:
        tasks: Ordered list of tasks to execute.
        root: The workspace root — a task's ``cwd`` wins for execution, and
            the check's artifacts (report, log) are kept under ``root``.
        changed_files: Files that triggered verification (legacy templating).
        should_stop: Asked while a check runs; True ends it with everything
            it started and raises ``CommandCancelled``.

    Returns:
        VerificationRound with one VerificationResult per task.
    """
    results: list[VerificationResult] = []
    for task in tasks:
        if should_stop is not None and should_stop():
            raise CommandCancelled("cancelled by the user")
        results.append(_run_single_task(task, root, changed_files, should_stop))
    return VerificationRound(results=results)


def _run_single_task(
    task: VerificationTask,
    root: str,
    changed_files: list[str] | None,
    should_stop: Callable[[], bool] | None = None,
) -> VerificationResult:
    """Run a single verification task as a subprocess (no shell)."""
    argv = list(task.argv) or _legacy_argv(task, root, changed_files)
    cwd = str(Path(task.cwd or root).resolve())
    base = dict(task_id=task.task_id, required=task.required, files=dict(task.files),
                cwd=cwd, argv=argv, project=task.project)

    if not argv:
        return VerificationResult(status="error", reason="empty_command",
                                  error_message="verification task has no command", **base)

    blocked = _preflight(argv, cwd, task)
    if blocked is not None:
        return VerificationResult(status="error", reason=blocked[0],
                                  error_message=blocked[1], **base)
    argv[0] = _executable_path(argv[0], cwd) or argv[0]   # no implicit cwd lookup
    _discard_stale_report(argv)

    start = time.monotonic()
    started_at = time.time()   # wall clock: report files are filtered by it
    try:
        # Fixed argv (resolved executable + exact arguments), never a shell.
        # A check never reads stdin: with the backend's own (a pipe with a
        # read pending on it in --serve mode) it would hang on Windows.
        # A check that overruns ends with everything it started (Maven's test
        # JVM, pytest's children).
        proc = run_tree(
            argv,
            shell=False,
            encoding="utf-8",
            errors="replace",
            timeout=task.timeout_ms / 1000,
            should_stop=should_stop,
            cwd=cwd,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        output = (proc.stdout + proc.stderr).strip()
        log_path = _write_log(task, output, root)

        if proc.returncode == 0:
            return VerificationResult(
                status="passed", exit_code=0, duration_ms=duration_ms,
                output_preview=report._passed_summary(output), log_path=log_path, **base,
            )
        found = report.collect(task, output, proc.returncode, Path(cwd), started_at)
        if task.project:
            # locations come out of the report relative to the project; everything
            # downstream (events, the model, the result) speaks workspace-relative
            for failure in found.failures:
                if failure.get("location"):
                    failure["location"] = f"{task.project}/{failure['location']}"
        if found.environment:
            # The run failed, but not because of the code: dependencies that
            # cannot be resolved, a JVM that will not start.  Nothing to repair.
            return VerificationResult(
                status="error", exit_code=proc.returncode, duration_ms=duration_ms,
                reason=found.environment, error_message=found.preview,
                output_preview=found.preview, log_path=log_path, **base,
            )
        return VerificationResult(
            status="failed", exit_code=proc.returncode, duration_ms=duration_ms,
            output_preview=found.preview or report._tail(output),
            error_message=f"exited with code {proc.returncode}"
            + (f"; {found.note}" if found.note else ""),
            failures=found.failures, failure_kind=found.kind,
            signature=report.signature(task.task_id, found.failures, output),
            log_path=log_path, **base,
        )
    except subprocess.TimeoutExpired:
        duration_ms = int((time.monotonic() - start) * 1000)
        return VerificationResult(
            status="error", duration_ms=duration_ms, reason="timeout",
            error_message=f"Timeout after {task.timeout_ms}ms; the check was stopped", **base,
        )
    except OSError as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        return VerificationResult(
            status="error", duration_ms=duration_ms, reason="execution_error",
            error_message=f"{type(exc).__name__}: {exc}", **base,
        )


def _discard_stale_report(argv: list[str]) -> None:
    """A JUnit report the task is about to write must not survive from an
    earlier run: if this run dies before writing its own, the old one would
    be read as the verdict on files it never saw."""
    path = report.junit_report(argv)
    if not path:
        return
    with contextlib.suppress(OSError):
        Path(path).unlink()


def _write_log(task: VerificationTask, output: str, root: str) -> str:
    """Keep the check's complete output in the agent state directory —
    evidence of every round, without touching the tree that was checked
    (and nothing of it is written when the directory cannot be made)."""
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}-{os.getpid()}-{task.task_id}-{time.time_ns() % 1_000_000:06d}.log"
        path = report.artifacts_dir(root, "logs", name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if len(output) > MAX_OUTPUT:
            output = "<earlier output truncated>\n" + output[-MAX_OUTPUT:]
        path.write_text(output, encoding="utf-8")
        return str(path)
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Preflight — refuse to spawn with a recorded reason
# ---------------------------------------------------------------------------


def _executable_path(exe: str, cwd: str | None = None) -> str | None:
    """Absolute path of *exe*, or None when it does not exist.

    A path with a directory part is a FILE and is taken relative to the
    directory the command will run in (*cwd*) — not to AiCoder's own working
    directory.  A bare name is first looked up as a file in that directory
    (a project's own wrapper, ``mvnw.cmd`` / ``mvnw``), then on PATH.
    """
    if os.sep in exe or (os.altsep and os.altsep in exe):
        full = exe if os.path.isabs(exe) else os.path.join(cwd or ".", exe)
        return os.path.abspath(full) if os.path.isfile(full) else None
    if cwd:
        local = os.path.join(cwd, exe)
        if os.path.isfile(local):
            return os.path.abspath(local)
    return shutil.which(exe)


def _missing_module(argv: list[str]) -> str:
    """``python -m <module>`` where <module> is not installed → its name."""
    if len(argv) < 3 or argv[1] != "-m":
        return ""
    current = os.path.normcase(os.path.abspath(sys.executable or ""))
    if current != os.path.normcase(os.path.abspath(argv[0])):
        return ""     # another interpreter: we cannot look inside it
    try:
        if importlib.util.find_spec(argv[2]) is None:
            return argv[2]
    except (ImportError, ValueError):
        return argv[2]
    return ""


def _missing_runtime(task: VerificationTask) -> str:
    """What a tool needs beyond its executable — today only Maven, which
    needs a JDK.  Returns the reason message, or ``""``."""
    if task.tool != "maven":
        return ""
    java_home = os.environ.get("JAVA_HOME", "")
    candidates = [os.path.join(java_home, "bin", exe) for exe in ("java", "java.exe")] if java_home else []
    if any(os.path.isfile(candidate) for candidate in candidates):
        return ""
    if shutil.which("java"):
        return ""
    return "JDK not found: set JAVA_HOME to a JDK 17+ installation, or put java on PATH"


def _preflight(
    argv: list[str], cwd: str, task: VerificationTask | None = None,
) -> tuple[str, str] | None:
    """(reason, message) when the command cannot start, else None."""
    if not argv[0]:
        return "empty_command", "verification task has an empty interpreter"
    if _executable_path(argv[0], cwd) is None:
        if task is not None and task.tool == "maven":
            return "tool_missing", (
                f"Maven not found: neither the project's wrapper (mvnw / mvnw.cmd) nor "
                f"'{argv[0]}' on PATH is available"
            )
        return "interpreter_missing", f"interpreter or executable not found: {argv[0]}"
    if not os.path.isdir(cwd):
        return "cwd_missing", f"working directory does not exist: {cwd}"
    missing = _missing_module(argv)
    if missing:
        return "tool_missing", f"module not installed in the current interpreter: {missing}"
    for needed in (task.needs if task is not None else ()):
        if not os.path.isfile(os.path.join(cwd, *needed.replace("\\", "/").split("/"))):
            return "tool_missing", (
                f"{needed} is missing in {Path(cwd).name}: the project's dependencies "
                "are not installed (no check can run until they are)"
            )
    runtime = _missing_runtime(task) if task is not None else ""
    if runtime:
        return "interpreter_missing", runtime
    return None


def _child_env() -> dict[str, str]:
    """Environment for verification children.

    ``PYTHONPYCACHEPREFIX`` keeps the ``.pyc`` files ``py_compile`` writes
    (and anything other tools compile) out of the workspace — a check must
    not change the tree it is checking.  ``PYTHONIOENCODING`` makes Python
    children speak UTF-8 on their pipes regardless of the locale.
    """
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault(
        "PYTHONPYCACHEPREFIX",
        os.path.join(tempfile.gettempdir(), "aicoder-pycache"),
    )
    return env


# ---------------------------------------------------------------------------
# Legacy command form — tokenized, still never a shell
# ---------------------------------------------------------------------------


def _legacy_argv(task: VerificationTask, root: str, changed_files: list[str] | None) -> list[str]:
    """argv for tasks built from a ``command`` template (older callers).

    ``{files}`` is substituted by whitespace joining, so this form cannot
    express a path that contains a space — which is exactly why the planner
    now emits ``argv``.  Kept for compatibility; still no shell is involved.
    """
    if not task.command:
        return []
    return _tokenize(_resolve_command(task.command, root, changed_files))


def _tokenize(command: str) -> list[str]:
    """Split a command string into argv without a shell (quotes removed)."""
    tokens = shlex.split(command, posix=False)
    out: list[str] = []
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        out.append(token)
    return out


# ---------------------------------------------------------------------------
# Template helpers (legacy command form)
# ---------------------------------------------------------------------------


def _resolve_command(
    template: str,
    root: str,
    changed_files: list[str] | None,
) -> str:
    """Substitute placeholders in command template."""
    files_str = " ".join(changed_files) if changed_files else ""
    modules_str = _extract_modules(changed_files)

    cmd = template
    cmd = cmd.replace("{files}", files_str)
    cmd = cmd.replace("{modules}", modules_str)
    cmd = cmd.replace("{root}", root)

    # Resolve test_files: for each source file, look for test_*.py or *_test.py
    if "{test_files}" in cmd:
        test_files = _resolve_test_files(root, changed_files)
        cmd = cmd.replace("{test_files}", " ".join(test_files))

    return cmd


def _extract_modules(files: list[str] | None) -> str:
    """Derive module import names from file paths."""
    if not files:
        return ""
    modules = []
    for f in files:
        p = Path(f)
        if p.suffix == ".py":
            mod = str(p.with_suffix("")).replace("/", ".").replace("\\", ".")
            if mod:
                modules.append(mod)
    return ", ".join(modules)


def _resolve_test_files(root: str, files: list[str] | None) -> list[str]:
    """Find test files corresponding to changed source files."""
    if not files:
        return []
    test_files: list[str] = []
    root_path = Path(root)
    for f in files:
        p = Path(f)
        if p.suffix != ".py":
            continue
        # Try common test file naming conventions
        stem = p.stem
        parent = p.parent
        candidates = [
            parent / f"test_{stem}.py",
            parent / f"{stem}_test.py",
            parent / "tests" / f"test_{stem}.py",
            parent / "test" / f"test_{stem}.py",
        ]
        for c in candidates:
            full = root_path / c
            if full.exists():
                test_files.append(str(c))
                break
    return test_files


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."
