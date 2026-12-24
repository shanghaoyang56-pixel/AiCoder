"""Subagents — parallel read-only investigation tasks.

A spawn_agent call runs 1..N sub-tasks, each in its OWN Coder instance and
session: fresh context, own WorkingSet, own event file (so ``aicoder trace``
shows subagent activity as separate sessions), silent IO that captures
output instead of printing it.

Safety scope (deliberate for v1):
  - subagents run in READ-ONLY modes (sniff by default, plan opt-in) —
    their tool calls never need approval, so they can run unattended
  - act-mode subagents are future work: an unattended agent that edits
    files needs an explicit auto-approval policy decision
  - at the time limit the wait ends and the subagents still running are told
    to stop: threads cannot be force-killed in Python, so each one ends at its
    next safe point (before a model call or a tool), like a cancelled run
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, wait

SUBAGENT_TIMEOUT_S = 300  # for all the tasks of one call together
MAX_PARALLEL_SUBAGENTS = 3
MAX_ANSWER_CHARS = 2000


class SilentIO:
    """Duck-typed IO that captures instead of printing. Never confirms."""

    def __init__(self, stop: threading.Event | None = None):
        self.captured: list[str] = []
        self._stop = stop or threading.Event()

    @property
    def cancel_requested(self) -> bool:
        """Read by the graph at every safe point."""
        return self._stop.is_set()

    @cancel_requested.setter
    def cancel_requested(self, _value: bool) -> None:
        """A run clears this when it starts; a stop from the parent stays."""

    def tool_output(self, message="", bold=False):
        text = str(message)
        if text.strip():
            self.captured.append(text[:500])

    def tool_error(self, message=""):
        self.tool_output(f"[error] {message}")

    def tool_warning(self, message=""):
        self.tool_output(f"[warn] {message}")

    def print_streaming(self, _chunk):
        pass

    def print_assistant_output(self, _text):
        pass

    def user_input(self, _message, log_only=True):
        pass

    def confirm_ask(self, _question, default="y"):
        return False  # read-only subagents must never confirm anything

    def read_text(self, filename):
        try:
            with open(filename, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def write_text(self, filename, content):
        self.tool_output(f"[blocked] subagent tried to write {filename}")


def parse_tasks(raw) -> list[dict]:
    """Parse spawn_agent payload: JSON array of {task, mode?}."""
    if isinstance(raw, str):
        raw = raw.strip()
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"tasks must be a JSON array — parse error: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise ValueError("tasks must be a non-empty JSON array of {task, mode?}")
    if len(raw) > 5:
        raise ValueError("at most 5 subagent tasks per call")
    tasks = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not str(item.get("task", "")).strip():
            raise ValueError(f"task {i}: missing 'task'")
        mode = str(item.get("mode", "sniff")).strip().lower()
        if mode not in ("sniff", "plan"):
            raise ValueError(f"task {i}: mode must be 'sniff' or 'plan' (read-only)")
        tasks.append({"task": str(item["task"]).strip()[:2000], "mode": mode})
    return tasks


_worker = threading.local()  # .stop: the Event that ends this thread's subagent


def run_subagent(parent_coder, task: str, mode: str = "sniff") -> dict:
    """Run one read-only subagent turn; returns answer + stats + log tail."""
    from .coders.base_coder import Coder
    from .io import InputOutput  # noqa: F401  (documented alternative base)

    sub_id = f"sub-{uuid.uuid4().hex[:10]}"
    silent = SilentIO(getattr(_worker, "stop", None))
    sub = Coder.create(
        main_model=parent_coder.main_model,
        io=silent,
        auto_commits=False,
        session_id=sub_id,
    )
    sub.tool_exec_state.mode = mode
    sub.tool_executor.set_mode(mode)

    from .agent_runtime import _create_runtime

    runtime = _create_runtime(sub)
    final = runtime.run_user_turn(task)
    answer = (final or "").strip()[:MAX_ANSWER_CHARS]

    stats: dict = {}
    try:
        from .observability.trace import load_events, summarize

        events_file = os.path.join(
            sub.root, ".aicoder", "events", f"{sub_id}.jsonl"
        )
        events = load_events(events_file)
        if events:
            s = summarize(events)
            stats = {
                "model_calls": s.model_calls,
                "tool_calls": s.tool_calls,
                "input_tokens": s.input_tokens,
                "output_tokens": s.output_tokens,
            }
    except Exception:
        pass

    return {
        "session_id": sub_id,
        "answer": answer,
        "stats": stats,
        "log_tail": silent.captured[-5:],
    }


def run_subagents_parallel(parent_coder, tasks: list[dict]) -> list[dict]:
    """Run subagent tasks in parallel (bounded); preserves input order.

    Returns after SUBAGENT_TIMEOUT_S at the latest.
    """
    stop = threading.Event()

    def work(task: dict) -> dict:
        _worker.stop = stop
        return run_subagent(parent_coder, task["task"], task["mode"])

    pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL_SUBAGENTS)
    try:
        futures = [pool.submit(work, task) for task in tasks]
        done, _ = wait(futures, timeout=SUBAGENT_TIMEOUT_S)
    finally:
        # Never wait here (``with`` would): that is what made the limit void.
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)

    results: list[dict] = []
    for task, future in zip(tasks, futures):
        if future not in done:
            results.append({"error": "timed out", "task": task["task"]})
        elif future.exception() is not None:
            exc = future.exception()
            results.append({"error": f"{type(exc).__name__}: {exc}"})
        else:
            results.append(future.result())
    return results
