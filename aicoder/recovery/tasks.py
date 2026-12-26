"""Tasks of a workspace — what the session logs say became of them (W5 / H15).

A task is one ``task_id``; each attempt at it is a run.  The logs under
``<root>/.aicoder/events/`` are the only source: listing reads them and
writes nothing.  A run without a terminal event is ``interrupted`` once the
process that started it is gone, and ``running`` while that process is
alive — so a second AiCoder on the same workspace is never mistaken for a
crash.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from ..harness.result import RUN_FINISHED_EVENT, RunResult
from ..observability.trace import events_dir, load_events
from .journal import Progress, _parts, recover

INTERRUPTED = "interrupted"
RUNNING = "running"


@dataclass
class TaskInfo:
    """One attempt at a task, as the log knows it."""

    run_id: str = ""
    task_id: str = ""
    session_id: str = ""
    goal: str = ""
    started_at: float = 0.0
    status: str = ""  # a terminal status, or interrupted / running
    finish_reason: str = ""
    iteration: int = 0
    last_event_seq: int = 0
    open_ops: int = 0  # operations without a result
    awaiting_approval: int = 0
    resumed_from: str = ""
    resumed_by: str = ""
    events_file: str = ""

    @property
    def interrupted(self) -> bool:
        return self.status == INTERRUPTED

    @property
    def open(self) -> bool:
        return self.status in (INTERRUPTED, RUNNING)


def pid_alive(pid: int) -> bool:
    """Is the process that started a run still there?"""
    if not pid or pid < 1:
        return False
    if pid == os.getpid():
        return True
    try:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
            finally:
                kernel32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except (OSError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# reading the logs
# ---------------------------------------------------------------------------


def session_logs(root: str) -> list[tuple[str, Path]]:
    """(session_id, log file) of one workspace, newest file first."""
    directory = events_dir(root)
    if not directory.is_dir():
        return []
    logs = [(p.stem, p) for p in sorted(directory.glob("*.jsonl"))]
    return sorted(logs, key=lambda item: item[1].stat().st_mtime, reverse=True)


def _last_line(path: Path, size: int = 8192) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            lines = [line for line in fh.read().split(b"\n") if line.strip()]
            return lines[-1].decode("utf-8", "replace") if lines else ""
    except OSError:
        return ""


def _ends_finished(path: Path) -> bool:
    try:
        return json.loads(_last_line(path)).get("kind") == "run_finished"
    except (ValueError, AttributeError):
        return False


def _tasks_of(events: list[dict], session_id: str, path: Path) -> list[TaskInfo]:
    starts = [e for e in events if e.get("kind") == "run_started"]
    if not starts:
        return []
    out: list[TaskInfo] = []
    resumed_by: dict[str, str] = {}
    for start in starts:
        run_id = str((start.get("payload") or {}).get("run_id", "") or "")
        if not run_id:
            continue
        p = recover(events, run_id)
        finished = p.finished or {}
        if p.resumed_from:
            resumed_by[p.resumed_from] = run_id
        open_ops = [op for op in p.ops.values() if op.result is None and op.skipped is None]
        status = finished.get("status", "") if finished else (RUNNING if pid_alive(p.pid) else INTERRUPTED)
        out.append(TaskInfo(
            run_id=run_id, task_id=p.task_id, session_id=session_id, goal=p.goal,
            started_at=p.started_at, status=status, finish_reason=str(finished.get("finish_reason", "") or ""),
            iteration=p.iteration, last_event_seq=p.last_event_seq, open_ops=len(open_ops),
            awaiting_approval=sum(1 for op in open_ops if op.started is None),
            resumed_from=p.resumed_from, events_file=str(path),
        ))
    for info in out:
        info.resumed_by = resumed_by.get(info.run_id, "")
    out.sort(key=lambda t: t.started_at, reverse=True)
    return out


def list_tasks(root: str) -> list[TaskInfo]:
    """Every attempt of every session of one workspace, newest first."""
    out: list[TaskInfo] = []
    for session_id, path in session_logs(root):
        out.extend(_tasks_of(load_events(str(path)), session_id, path))
    return out


def find_interrupted(root: str) -> list[TaskInfo]:
    """The attempts that ended without a terminal event and whose process is
    gone — what a plain message reports and ``/resume-task`` continues.

    A session whose last line is a terminal event has nothing open (a run
    always ends with it), so only those files are read in full."""
    out: list[TaskInfo] = []
    for session_id, path in session_logs(root):
        if _ends_finished(path):
            continue
        events = load_events(str(path))
        out.extend(t for t in _tasks_of(events, session_id, path) if t.interrupted)
    return out


def resolve_task(root: str, target: str = "", *, only_open: bool = False) -> tuple[TaskInfo, list[dict]] | None:
    """The task *target* names — by run id, task id, or an unambiguous tail of
    either — with its session's events.  Empty *target* means the most recent
    interrupted attempt."""
    target = (target or "").strip()
    candidates = list_tasks(root)
    if only_open:
        candidates = [t for t in candidates if t.interrupted]
    if not target:
        chosen = candidates[0] if candidates else None
    else:
        exact = [t for t in candidates if target in (t.run_id, t.task_id)]
        tailed = [t for t in candidates if len(target) >= 4 and (t.run_id.endswith(target) or t.task_id.endswith(target))]
        chosen = exact[0] if exact else tailed[0] if len(tailed) == 1 else None
    if chosen is None:
        return None
    return chosen, load_events(chosen.events_file)


# ---------------------------------------------------------------------------
# closing an interrupted attempt
# ---------------------------------------------------------------------------


def closing_result(progress: Progress, resumed_by: str = "", versions: dict | None = None) -> RunResult:
    """The one terminal record of an attempt whose process ended: it did not
    complete, and this says where it stopped and what it had changed.
    ``versions`` (``RecoveryPlan.left_on_disk()``) names the files that were
    verified to be on disk as the attempt wrote them."""
    reason = (f"进程在运行中终止（第 {progress.iteration} 轮，事件 {progress.last_event_seq}）。")
    if resumed_by:
        reason += f"由 {resumed_by} 接续。"
    now = time.time()
    left = {path: entry["digest"] for path, entry in (versions or {}).items()} if versions else {}
    return RunResult(
        run_id=progress.run_id, status="failed", finish_reason="interrupted", reason=reason,
        session_id=progress.session_id, task_id=progress.task_id,
        changed_files=left or dict(progress.versions), unresolved_changes=progress.unresolved,
        unseen_commands=progress.unseen,
        budget={"limits": dict(progress.budget_limits), "used": dict(progress.budget_used),
                "remaining": {}, "stopped": ""},
        started_at=progress.started_at or now, finished_at=now,
        duration_ms=int(max(0.0, now - (progress.started_at or now)) * 1000),
        phase=progress.phase or "acting",
    )


def close_in(events, progress: Progress, resumed_by: str = "", versions: dict | None = None) -> None:
    """Append that record to the interrupted attempt's own log — under its
    run id, so a consumer counting ``run_finished`` per run sees it right."""
    mine = events.run_id
    events.run_id = progress.run_id
    try:
        events.append(iteration=-1, kind=RUN_FINISHED_EVENT,
                      payload=closing_result(progress, resumed_by, versions).to_dict())
    finally:
        events.run_id = mine


# ---------------------------------------------------------------------------
# what people are told
# ---------------------------------------------------------------------------


def format_tasks(tasks: list[TaskInfo], root: str) -> list[str]:
    if not tasks:
        return [f"No task in this workspace ({root})."]
    lines = [f"{'RUN':<18} {'STATUS':<15} {'OPEN':>4}  {'SESSION':<14} GOAL"]
    for t in tasks:
        goal = (t.goal or "")[:60].replace("\n", " ")
        lines.append(f"{t.run_id:<18} {t.status:<15} {t.open_ops:>4}  {t.session_id[:14]:<14} {goal}")
    interrupted = [t for t in tasks if t.interrupted]
    if interrupted:
        lines.append("")
        lines.append("Interrupted attempts are continued with an explicit command — a plain message "
                     "starts a new task and approves nothing:")
        for t in interrupted[:5]:
            lines.append(f"  /resume-task {t.run_id}    {t.goal[:50]}")
    return lines


def _git(root: str, *args: str) -> str:
    import subprocess

    try:
        # stdin of its own: the backend's (a pipe with a read pending in
        # --serve mode) would make the child hang on Windows
        proc = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def diff_report(root: str, info: TaskInfo, events: list[dict], limit: int = 120) -> list[str]:
    """``/task-diff``: what the task did against what is on disk now, and
    the live diff of its files.  Reads only."""
    from .journal import build_plan, report_lines

    plan = build_plan(root, events, info.run_id)
    lines = [f"Task {info.task_id} — attempt {info.run_id} ({info.status}) — goal: {info.goal}"]
    if info.resumed_from:
        lines.append(f"  continues {info.resumed_from}")
    if info.resumed_by:
        lines.append(f"  continued by {info.resumed_by}")
    lines += report_lines(plan)
    paths = sorted({*plan.versions, *(c["path"] for c in plan.conflicts),
                    *(p for e in plan.completed for p in e.get("reused", []) + e.get("conflicted", []))})
    if paths:
        diff = _git(root, "diff", "--no-color", "HEAD", "--", *paths).splitlines()
        lines.append(f"  git diff of the task's files ({len(paths)}): " + ", ".join(paths))
        lines += ["    " + line for line in diff[:limit]]
        if len(diff) > limit:
            lines.append(f"    … {len(diff) - limit} more line(s)")
    return lines
