"""RunResult — the structured outcome of one run (W2 / H05).

Identifiers, each with its own lifetime:

    session_id   the conversation
    task_id      the goal (a task thread when the caller has one)
    run_id       ONE attempt at the goal — one ``run_user_turn``
    tool_call_id one tool invocation inside the run

A :class:`RunResult` answers two questions with evidence: *why did the run
end* (status + finish_reason + reason) and *can the work be delivered*
(changed files with their final digests, the checks that ran on exactly
those versions, whether they were committed).

``phase`` elsewhere in the graph only says which stage the graph is in; it
never carries an outcome.  ``Coder.run()`` keeps returning the final text
for compatibility — ``RunResult.final_response`` is that text.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

RunStatus = Literal[
    "running",
    "succeeded",
    "failed",
    "blocked",
    "unverified",
    "budget_exhausted",
    "cancelled",
]

#: Where a token figure comes from (W4 / H10).
TokenQuality = Literal["measured", "estimated", "unknown"]

#: A run is over once its status is one of these.  ``running`` is the only
#: non-terminal value and never appears on a terminal event.
TERMINAL_STATUSES: tuple[str, ...] = (
    "succeeded", "failed", "blocked", "unverified", "budget_exhausted", "cancelled",
)

RUN_STARTED_EVENT = "run_started"
RUN_FINISHED_EVENT = "run_finished"

#: Finish reasons of runs that ended BEFORE the finalize step (exception,
#: cancellation, missing result).  They carry no final response, and the
#: runtime — not the graph — reports and archives them.
ABORTED_REASONS: frozenset[str] = frozenset({
    "llm_error", "runtime_error", "no_result", "user_cancelled", "not_terminal",
})


@dataclass
class Usage:
    """What the run consumed, taken from the run's own ``model_call`` events.

    W4 / H10 — a token figure says where it came from:

        ``measured``   the provider reported it
        ``estimated``  the provider reported nothing; the size of the request
                       and the answer was used (flagged, never passed off as
                       measured)
        ``unknown``    nothing to measure or estimate from — a request that
                       failed, an event without numbers, a record with no
                       usage at all

    Missing data is never a real 0: when nothing is known the token figures
    are ``None`` and :attr:`unknown_calls` says how many requests they belong
    to.  A retried request is a second billed request (:attr:`model_attempts`
    counts every attempt, :attr:`retries` the ones after the first).
    """

    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    token_quality: TokenQuality | None = None  # resolved in __post_init__
    model_attempts: int = 0
    unknown_calls: int = 0

    def __post_init__(self) -> None:
        if self.token_quality is None:
            has_figures = self.input_tokens is not None or self.output_tokens is not None
            self.token_quality = "measured" if has_figures and not self.unknown_calls else "unknown"
        if not self.model_attempts:
            self.model_attempts = self.model_calls

    @property
    def estimated(self) -> bool:
        """Pre-W4 name of "the token figures are estimates"."""
        return self.token_quality == "estimated"

    @property
    def retries(self) -> int:
        return max(0, self.model_attempts - self.model_calls)

    def to_dict(self) -> dict:
        return {
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "estimated": self.estimated,
            "token_quality": self.token_quality,
            "model_attempts": self.model_attempts,
            "unknown_calls": self.unknown_calls,
        }

    @classmethod
    def from_events(cls, events) -> "Usage":
        """Aggregate ``model_call`` / tool events (dicts, in order).

        An event counts once, whatever ``event_id`` it repeats — a replayed
        log must not double the bill.  Tool calls are counted from the
        ``tool_result`` / ``tool_error`` events (one per executed call, either
        runner); a record that only carries ``tool_call`` events is counted
        from those.
        """
        usage = cls()
        seen: set = set()
        calls = attempts = unknown = 0
        input_tokens = output_tokens = 0
        estimated = False
        costs: list[float] = []
        results = declared = 0
        for ev in events:
            event_id = ev.get("event_id")
            if event_id:
                if event_id in seen:
                    continue
                seen.add(event_id)
            kind = ev.get("kind", "")
            payload = ev.get("payload", {}) or {}
            if kind == "model_call":
                calls += 1
                tries = max(1, int(payload.get("attempts") or 1))
                attempts += tries
                tokens_in, tokens_out = payload.get("input_tokens"), payload.get("output_tokens")
                if isinstance(tokens_in, int) and isinstance(tokens_out, int):
                    # the attempts that failed before this one reported nothing
                    unknown += tries - 1
                    input_tokens += tokens_in
                    output_tokens += tokens_out
                    estimated = estimated or bool(payload.get("estimated"))
                else:
                    unknown += tries
                if payload.get("cost_usd") is not None:
                    costs.append(float(payload["cost_usd"]))
            elif kind in ("tool_result", "tool_error"):
                results += 1
            elif kind == "tool_call":
                declared += 1
        usage.model_calls = calls
        usage.model_attempts = attempts
        usage.tool_calls = results or declared
        usage.unknown_calls = unknown
        usage.cost_usd = round(sum(costs), 6) if costs else None
        if input_tokens or output_tokens:
            usage.input_tokens = input_tokens
            usage.output_tokens = output_tokens
        if unknown or not calls or not (input_tokens or output_tokens):
            usage.token_quality = "unknown"
        else:
            usage.token_quality = "estimated" if estimated else "measured"
        return usage


@dataclass
class RunResult:
    """Terminal (or in-progress) outcome of one run.

    ``changed_files`` maps each workspace-relative path to the sha256 of the
    content after the agent's last write; ``checks`` lists the verification
    results that speak about exactly those versions, so a reader can tell
    which evidence is fresh and which is not.
    """

    run_id: str
    status: RunStatus
    finish_reason: str = ""  # stable machine-readable code (see completion.py)
    final_response: str = ""
    reason: str = ""  # human-readable: why the run ended this way
    session_id: str = ""
    task_id: str = ""
    turn_id: str = ""
    changed_files: dict[str, str] = field(default_factory=dict)
    unresolved_changes: int = 0
    # Shell commands that ran and whose visible changes are all in
    # ``changed_files``; what git cannot see of them was not checked.
    unseen_commands: int = 0
    checks: list[dict] = field(default_factory=list)
    unmet: list[str] = field(default_factory=list)  # missing evidence / unmet requirements
    rejected: list[dict] = field(default_factory=list)  # tool calls the user / policy refused
    usage: Usage = field(default_factory=Usage)
    commit: str = ""  # commit sha when the run auto-committed
    commit_skipped: str = ""  # why auto-commit was deliberately skipped
    # W3: how the repair loop went — rounds with a failed required check, and
    # the tests that were already failing before the run (one entry per
    # project whose baseline was taken, whatever it found).
    repair_rounds: int = 0
    preexisting_failures: list[dict] = field(default_factory=list)
    # W4 / H10: the run's budget as it was spent — limits, use, and the
    # dimension that stopped the run ({} when the run had no budget).
    budget: dict = field(default_factory=dict)
    phase: str = ""  # graph phase at exit — informational only
    error: str = ""  # fatal error message (status == "failed")
    # W5 / H14: the attempt this run continues after an interruption ("" when
    # it is a fresh task).  Set by the orchestrator, reported as is.
    resumed_from: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    duration_ms: int = 0

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "finish_reason": self.finish_reason,
            "final_response": self.final_response,
            "reason": self.reason,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "changed_files": dict(self.changed_files),
            "unresolved_changes": self.unresolved_changes,
            "unseen_commands": self.unseen_commands,
            "checks": [dict(c) for c in self.checks],
            "unmet": list(self.unmet),
            "rejected": [dict(r) for r in self.rejected],
            "usage": self.usage.to_dict(),
            "commit": self.commit,
            "commit_skipped": self.commit_skipped,
            "repair_rounds": self.repair_rounds,
            "preexisting_failures": [dict(p) for p in self.preexisting_failures],
            "budget": dict(self.budget),
            "phase": self.phase,
            "error": self.error,
            "resumed_from": self.resumed_from,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "RunResult":
        """Rebuild from a dict, tolerating older / partial payloads."""
        d = dict(data or {})
        known = {f for f in cls.__dataclass_fields__ if f != "usage"}
        kwargs = {k: d[k] for k in known if k in d}
        if "usage" in d:
            kwargs["usage"] = Usage(**{
                k: v for k, v in (d["usage"] or {}).items()
                if k in Usage.__dataclass_fields__
            })
        if not kwargs.get("run_id"):
            kwargs["run_id"] = ""
        if "status" not in kwargs:
            kwargs["status"] = "running"
        return cls(**kwargs)


@dataclass
class RunContext:
    """One attempt at a task, while it is running.

    ``finish`` records the terminal result and emits ``run_finished``.  It is
    idempotent: whichever path gets there first (normal finalize, an
    exception, a cancellation) writes the single terminal event, and every
    later call is a no-op that returns the recorded result.
    """

    run_id: str
    session_id: str
    task_id: str
    turn_id: str = ""
    goal: str = ""
    expect_change: bool | None = None
    required_checks: tuple[str, ...] = ()
    allow_test_changes: bool = False  # the run may alter existing tests and still succeed
    started_at: float = field(default_factory=time.time)
    step_store: Any = None
    # Paths that already had uncommitted changes when the run started — the
    # user's work.  The agent may edit them, but never auto-commit them.
    user_dirty_paths: frozenset[str] = frozenset()
    result: RunResult | None = None
    finalizer: Any = None  # optional callable(result) -> result, run once
    # W4 / H10: the run's budget while it is running (harness.budget.BudgetTracker).
    budget: Any = None
    # W5 / H13–H14: the uncommitted state of the workspace before the run
    # (workspace.baseline.WorkspaceBaseline.to_dict(), or None without a
    # repository), the process that runs it, the attempt it continues and the
    # operation journal (recovery.journal.OperationJournal).
    baseline: dict | None = None
    pid: int = 0
    resumed_from: str = ""
    journal: Any = None

    def started_event(self) -> dict:
        event = {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "goal": self.goal[:500],
            "expect_change": self.expect_change,
            "required_checks": list(self.required_checks),
            "allow_test_changes": self.allow_test_changes,
            "started_at": self.started_at,
            "pid": self.pid,
            "resumed_from": self.resumed_from,
        }
        if self.budget is not None:
            event["budget"] = self.budget.limits.to_dict()
        # Digests of the user's uncommitted files, never their content: what
        # tells "the run changed this" from "the user had changed it" later.
        if self.baseline:
            event["baseline"] = self.baseline
            event["user_dirty_paths"] = sorted(
                path for name in ("staged", "unstaged", "untracked") for path in (self.baseline.get(name) or {})
            )
        return event

    def finish(self, result: RunResult, event_store=None) -> RunResult:
        """Record ``result`` as THE terminal outcome — exactly once."""
        if self.result is not None:
            return self.result
        result.run_id = result.run_id or self.run_id
        result.session_id = result.session_id or self.session_id
        result.task_id = result.task_id or self.task_id
        result.turn_id = result.turn_id or self.turn_id
        result.started_at = result.started_at or self.started_at
        result.finished_at = result.finished_at or time.time()
        result.duration_ms = result.duration_ms or int(
            (result.finished_at - result.started_at) * 1000
        )
        if not result.terminal:
            # A finished run is by definition terminal; never persist "running".
            result.status = "failed"
            result.finish_reason = result.finish_reason or "not_terminal"
        if self.finalizer is not None:
            result = self.finalizer(result)
        self.result = result
        if event_store is not None:
            try:
                event_store.append(
                    iteration=-1, kind=RUN_FINISHED_EVENT, payload=result.to_dict(),
                )
            except Exception:
                pass  # the result is recorded even if its event cannot be written
        return result


def attach_workspace(result: RunResult, versions: dict[str, str], unresolved: int = 0,
                     unseen: int = 0) -> RunResult:
    """Record what the run changed so far — used on every exit path, so an
    interrupted or failed run still tells the user which files it touched."""
    result.changed_files = dict(versions)
    result.unresolved_changes = int(unresolved or 0)
    result.unseen_commands = int(unseen or 0)
    return result


def result_text(result: RunResult | None) -> str | None:
    """The text ``Coder.run()`` has always returned: the final response, or
    None when the run did not produce one (error, cancellation)."""
    if result is None:
        return None
    if result.finish_reason in ABORTED_REASONS and result.status in ("failed", "cancelled"):
        return None
    return result.final_response
