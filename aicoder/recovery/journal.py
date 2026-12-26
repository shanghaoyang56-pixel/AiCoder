"""Operation journal — the durable record a recovery reads (W5 / H14).

Every action with a side effect is written to the session's event log BEFORE
it runs and again once it has finished, and progress is saved as a checkpoint
that names the last event it covers:

    op_started      {op_id, tool, targets: [{path, before, content}], verifiable}
        ── the bytes land on disk ──
    tool_result     {op_id, tool_meta: {effects: [{path, before, after}]}}
    run_checkpoint  {last_event_seq, iteration, versions, budget_used, ops}

So after a crash the log can say, for every operation, which of four things
is true — and nothing is ever done on its behalf beyond that:

    not started   the target is still what it was before: nothing happened
    landed        the target is exactly the content the tool meant to write
    done          the result was recorded
    unknown       anything else: stop and ask

What a recovery may do follows from that, and from one rule: a new plain
message is never an approval.  An operation whose start was recorded had been
authorized and may run once if nothing happened; one that only has an intent
(the process ended while the approval was pending) goes through the permission
step again; one whose outcome cannot be verified — every shell command, a file
that is neither the old nor the intended content — is never re-run
automatically.

Fault points: setting ``AICODER_FAULT`` to one of :data:`FAULT_POINTS` ends
the process hard at that point of the timeline.  They exist for the W5
acceptance (``tests/w5_harness.py``) and are inert otherwise.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any

from ..events.types import DURABLE_KINDS
from ..tools.result import FileEffect, digest_bytes, file_digest, unknown_scope_effect, unseen_scope_effect
from ..verification.existing_tests import KEPT_TESTS
from ..workspace import baseline as workspace_baseline
from ..workspace.baseline import WorkspaceBaseline

HARD_EXIT = 137

#: Event kinds this module adds to the session log.
OP_STARTED = "op_started"
RUN_CHECKPOINT = "run_checkpoint"

#: Where ``AICODER_FAULT`` can end the process.  The first three are the
#: stage's timeline (intent, result, checkpoint); the last two are the waits.
FAULT_POINTS = (
    "w5_before_write",        # the tool decided to write — nothing on disk yet
    "w5_after_write",         # the bytes are on disk — no result event yet
    "w5_before_checkpoint",   # the result event is stored — the checkpoint is not
    "w5_after_shell",         # the command ran — its result was never recorded
    "w5_waiting_approval",    # the run is waiting for the user's approval
)

#: Refusal codes on ``tool_skipped`` events.
BUDGET_REFUSAL = "budget_exhausted"
USER_REJECTED = "user_rejected"
POLICY_DENIED = "permission_denied"
#: W6 / H16: the run needed an approval and had nobody to ask (``aicoder
#: exec``).  Nobody decided, so it is not a refusal: should the task be
#: continued where somebody CAN answer, the call is asked again.
UNATTENDED = "approval_unavailable"


_FAULT_SEEN: dict[str, int] = {}


def fault_point(name: str) -> None:
    """End the process hard when ``AICODER_FAULT`` names *name* — the first
    time it is reached, or the n-th with ``<name>:<n>``.

    No exception, no cleanup, no terminal event: what a crash leaves behind.
    """
    want = os.environ.get("AICODER_FAULT")
    if not want or want.partition(":")[0] != name:
        return
    _FAULT_SEEN[name] = seen = _FAULT_SEEN.get(name, 0) + 1
    nth = want.partition(":")[2]
    try:
        if not nth or int(nth) == seen:
            os._exit(HARD_EXIT)
    except ValueError:
        return


# ---------------------------------------------------------------------------
# identities
# ---------------------------------------------------------------------------


def content_digest(text: str) -> str:
    """sha256 of a text with every line ending read as LF — the identity of
    what a tool meant to write, whatever newline convention the IO lands."""
    return hashlib.sha256(text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")).hexdigest()


def verify_content(root: str, rel: str, expected: str) -> bool:
    """Is the file at *rel* exactly the text *expected* is the digest of?"""
    try:
        with open(os.path.join(root, *rel.split("/")), "rb") as fh:
            text = fh.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return content_digest(text) == expected


def params_digest(params: Any) -> str:
    """Identity of a tool call's arguments (key order does not matter)."""
    try:
        canonical = json.dumps(params, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        canonical = repr(params)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def disk_digest(root: str, rel: str) -> str:
    return file_digest(os.path.join(root, *rel.split("/"))) or ""


# ---------------------------------------------------------------------------
# the journal of a running attempt
# ---------------------------------------------------------------------------


def journal_for(coder) -> "OperationJournal | None":
    """The journal of the run *coder* is executing, or None outside a run
    (direct executor calls, stub coders in tests)."""
    run_id = getattr(coder, "_run_id", None)
    if not isinstance(run_id, str) or not run_id:
        return None
    from ..runners import get_run

    run = get_run(run_id)
    journal = getattr(run, "journal", None) if run is not None else None
    return journal if isinstance(journal, OperationJournal) else None


def target(root: str, full_path: str, before: str | None, content: str) -> dict:
    """One file a tool is about to write: where, what is there now, and the
    digest of what it will be."""
    from ..tools.result import relative_path

    return {"path": relative_path(full_path, root), "before": before or "", "content": content_digest(content)}


class OperationJournal:
    """Writes the record of one attempt and keeps its progress in step.

    Created by ``AgentAppRunner`` at the start of a run and hung on the
    ``RunContext``; handlers reach it through :func:`journal_for`.  It
    subscribes to the run's event store, so the same :func:`fold_event` that
    replays a log after a crash also keeps the live progress — a checkpoint
    is simply that progress written down, with the seq of the last event it
    covers.
    """

    def __init__(self, events, run_id: str, coder, *, progress: "Progress | None" = None) -> None:
        self.events = events
        self.run_id = run_id
        self.coder = coder
        self.root = str(getattr(coder, "root", "") or "")
        self.iteration = 0
        self.progress = progress if progress is not None else Progress(run_id=run_id)
        self.progress.run_id = run_id
        self._shell_before: WorkspaceBaseline | None = None
        events.subscribe(self._on_event)

    def _on_event(self, record) -> None:
        if (getattr(record, "run_id", "") or "") == self.run_id:
            fold_event(self.progress, record)

    # -- starting a side effect ---------------------------------------------
    def begin(self, tool_call, *, targets: list[dict], verifiable: bool) -> None:
        """Record that *tool_call* is about to change the workspace — written
        and flushed BEFORE the first byte moves."""
        self.events.append(iteration=self.iteration, kind=OP_STARTED, payload={
            "op_id": tool_call.id,
            "tool": tool_call.name,
            "params_digest": params_digest(tool_call.params),
            "targets": targets,
            "verifiable": bool(verifiable),
            "approval": getattr(tool_call, "approval", "") or "",
            "iteration": self.iteration,
        })

    # -- shell commands (W5 / H13) ------------------------------------------
    def _watched(self) -> list[str]:
        touched = getattr(self.coder, "touched", None)
        versions = getattr(touched, "versions", None)
        paths = list(versions) if isinstance(versions, dict) else []
        for op in self.progress.ops.values():
            paths += [t["path"] for t in op.targets if t.get("path")]
        return list(dict.fromkeys(paths))

    def before_shell(self) -> WorkspaceBaseline | None:
        """The workspace as it is just before a command runs."""
        if not self.root:
            return None
        try:
            self._shell_before = workspace_baseline.capture(self.root, self._watched())
        except Exception:
            self._shell_before = None
        return self._shell_before

    def after_shell(self, command: str, level) -> list[FileEffect]:
        """What the command visibly changed, for the ledger.  A diff git can
        see is reported as real effects.  Unless the command is one whose
        whole effect IS such a diff, a marker says what is left open: "unseen"
        when git accounts for everything it watches, "unknown" when not."""
        before, self._shell_before = self._shell_before, None
        if before is None or not before.git:
            return [unknown_scope_effect("run_shell")]
        try:
            after = workspace_baseline.recapture(self.root, before)
        except Exception:
            return [unknown_scope_effect("run_shell")]
        effects = workspace_baseline.shell_effects(before, after)
        whole = after.head == before.head and workspace_baseline.attributable(command, level, self.root)
        if not whole:
            seen = workspace_baseline.accounted_for(before, after)
            effects.append((unseen_scope_effect if seen else unknown_scope_effect)("run_shell"))
        return effects

    # -- progress -------------------------------------------------------------
    def record_recovered(self, observation: dict) -> None:
        """Put the result of an operation that had already landed before the
        interruption into THIS attempt's log: it is done, without having run
        here — so a second interruption finds it done as well."""
        self.events.append(iteration=self.iteration, kind="tool_result", payload={
            "observation": observation.get("output", ""),
            "tool_call_id": observation.get("tool_call_id", ""),
            "recovered": True,
            "tool_meta": {"success": True, "rejected": False, "tool_name": observation.get("tool_name", ""),
                          "effects": [dict(e) for e in observation.get("effects") or []],
                          "summary": observation.get("summary", ""), "recovered": True},
        })

    def checkpoint(self, state: dict | None = None) -> None:
        """Save the progress with the seq of the last event it covers."""
        fault_point("w5_before_checkpoint")
        self.iteration = int(((state or {}).get("loop_count", self.iteration)) or 0)
        self.progress.iteration = self.iteration
        if state is not None:
            self.progress.phase = str(state.get("phase", "") or "")
        self.events.append(iteration=self.iteration, kind=RUN_CHECKPOINT,
                           payload=self.progress.to_checkpoint())


# ---------------------------------------------------------------------------
# progress — what the log of one run says
# ---------------------------------------------------------------------------


@dataclass
class OpRecord:
    """One tool call as the log knows it: its intent, its start, its end."""

    op_id: str = ""
    tool: str = ""
    params: dict = field(default_factory=dict)
    params_digest: str = ""
    iteration: int = 0
    step_id: str = ""
    seq_call: int = -1
    seq_started: int = -1
    seq_result: int = -1
    seq_skipped: int = -1
    started: dict | None = None
    result: dict | None = None
    skipped: dict | None = None

    @property
    def targets(self) -> list[dict]:
        return [t for t in ((self.started or {}).get("targets") or []) if isinstance(t, dict)]

    @property
    def effects(self) -> list[dict]:
        meta = (self.result or {}).get("tool_meta") or {}
        return [e for e in (meta.get("effects") or []) if isinstance(e, dict)]

    @property
    def paths(self) -> list[str]:
        found = [t["path"] for t in self.targets if t.get("path")]
        found += [e["path"] for e in self.effects if e.get("path")]
        return list(dict.fromkeys(found))

    @property
    def state(self) -> str:
        if self.result is not None:
            return "done"
        if self.skipped is not None:
            return "skipped"
        if self.started is not None:
            return "started"
        return "intent" if self.tool else ""

    def summary(self) -> dict:
        return {"tool": self.tool, "state": self.state, "iteration": self.iteration, "step_id": self.step_id,
                "seq_call": self.seq_call, "seq_started": self.seq_started, "seq_result": self.seq_result,
                "seq_skipped": self.seq_skipped}


def _zero_budget() -> dict:
    return {"model_calls": 0, "tool_calls": 0, "repairs": 0, "seconds": 0.0}


@dataclass
class Progress:
    """Everything the log of one run says about how far it got."""

    run_id: str = ""
    session_id: str = ""
    task_id: str = ""
    goal: str = ""
    expect_change: bool | None = None
    required_checks: list[str] = field(default_factory=list)
    allow_test_changes: bool = False
    started_at: float = 0.0
    pid: int = 0
    budget_limits: dict = field(default_factory=dict)
    baseline: dict | None = None
    user_dirty_paths: list[str] = field(default_factory=list)
    resumed_from: str = ""
    last_event_seq: int = 0
    iteration: int = 0
    phase: str = ""
    ops: dict[str, OpRecord] = field(default_factory=dict)
    budget_used: dict = field(default_factory=_zero_budget)
    stall: dict = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)  # path -> digest after the last confirmed write
    unresolved: int = 0
    unseen: int = 0
    verification: dict[int, list[dict]] = field(default_factory=dict)  # iteration -> results
    baselines: dict[str, dict] = field(default_factory=dict)  # W3: pre-run test results
    rejected: list[dict] = field(default_factory=list)
    checkpoints: int = 0
    finished: dict | None = None

    @property
    def interrupted(self) -> bool:
        return self.finished is None

    def rounds(self) -> list[dict]:
        return [{"iteration": it, "results": [dict(r) for r in results]}
                for it, results in sorted(self.verification.items())]

    # -- the checkpoint -----------------------------------------------------
    def to_checkpoint(self) -> dict:
        return {
            "run_id": self.run_id, "last_event_seq": self.last_event_seq, "iteration": self.iteration,
            "phase": self.phase, "versions": dict(self.versions), "unresolved": self.unresolved,
            "unseen": self.unseen,
            "budget_used": dict(self.budget_used), "stall": dict(self.stall),
            "ops": {op_id: op.summary() for op_id, op in self.ops.items()},
            "checkpoints": self.checkpoints + 1,
        }

    @classmethod
    def from_checkpoint(cls, payload: dict) -> "Progress":
        d = payload or {}
        p = cls(run_id=str(d.get("run_id", "") or ""), last_event_seq=int(d.get("last_event_seq", 0) or 0),
                iteration=int(d.get("iteration", 0) or 0), phase=str(d.get("phase", "") or ""),
                checkpoints=int(d.get("checkpoints", 0) or 0))
        p.versions = {k: str(v) for k, v in (d.get("versions") or {}).items()}
        p.unresolved = int(d.get("unresolved", 0) or 0)
        p.unseen = int(d.get("unseen", 0) or 0)
        p.budget_used = {**_zero_budget(), **(d.get("budget_used") or {})}
        p.stall = dict(d.get("stall") or {})
        for op_id, s in (d.get("ops") or {}).items():
            op = p.ops[op_id] = OpRecord(op_id=op_id)
            op.tool = str(s.get("tool", "") or "")
            op.iteration = int(s.get("iteration", 0) or 0)
            op.step_id = str(s.get("step_id", "") or "")
            for key in ("seq_call", "seq_started", "seq_result", "seq_skipped"):
                setattr(op, key, int(s.get(key, -1)))
            state = s.get("state", "intent")
            op.started = {"targets": []} if state in ("started", "done") and op.seq_started >= 0 else None
            op.result = {} if state == "done" else None
            op.skipped = {} if state == "skipped" else None
        return p


def _parts(ev) -> tuple[str, dict, int, str, int]:
    if isinstance(ev, dict):
        return (str(ev.get("kind", "")), ev.get("payload") or {},
                int(ev.get("seq", -1) if ev.get("seq") is not None else -1),
                str(ev.get("run_id", "") or ""), int(ev.get("iteration", 0) or 0))
    return (str(getattr(ev, "kind", "")), getattr(ev, "payload", None) or {},
            int(getattr(ev, "seq", -1) or -1), str(getattr(ev, "run_id", "") or ""),
            int(getattr(ev, "iteration", 0) or 0))


def _op(p: Progress, op_id: str) -> OpRecord:
    op = p.ops.get(op_id)
    if op is None:
        op = p.ops[op_id] = OpRecord(op_id=op_id)
    return op


def _note_call(p: Progress, payload: dict, iteration: int, seq: int) -> OpRecord:
    op_id = str(payload.get("tool_call_id") or "")
    step_id = str(payload.get("step_id", "") or "")
    if not op_id:  # written before W5: identifiable only within its step
        op_id = f"~{iteration}:{step_id}:{sum(1 for o in p.ops.values() if o.step_id == step_id and o.iteration == iteration)}"
    op = _op(p, op_id)
    op.tool = str(payload.get("tool_name", "") or op.tool)
    raw = payload.get("tool_input", {})
    op.params = dict(raw) if isinstance(raw, dict) else {"raw": raw}
    op.params_digest = params_digest(op.params)
    op.iteration, op.step_id, op.seq_call = iteration, step_id, seq
    return op


def _op_for_result(p: Progress, payload: dict, iteration: int) -> OpRecord | None:
    op_id = str(payload.get("tool_call_id") or "")
    if op_id:
        return _op(p, op_id)
    step_id = str(payload.get("step_id", "") or "")
    for op in reversed(list(p.ops.values())):
        if op.step_id == step_id and op.iteration == iteration and op.result is None and op.op_id.startswith("~"):
            return op
    return None


def _apply_effects(p: Progress, op: OpRecord) -> None:
    for e in op.effects:
        action = e.get("action")
        if action == "unknown":
            p.unresolved += 1
        elif action == "unseen":
            p.unseen += 1
        elif action in ("created", "modified", "deleted") and e.get("path"):
            p.versions[e["path"]] = str(e.get("after", "") or "")


def _note_refusal(p: Progress, tool: str, code: str, reason: str, by: str) -> None:
    p.rejected.append({"tool_name": tool, "reason": reason, "by": by})


def fold_event(p: Progress, ev) -> None:
    """Fold one event of the run into its progress."""
    kind, payload, seq, _run_id, iteration = _parts(ev)
    if seq >= 0 and seq > p.last_event_seq:
        p.last_event_seq = seq
    if kind == RUN_CHECKPOINT:
        p.checkpoints += 1
        return
    if kind == "run_started":
        p.run_id = str(payload.get("run_id", "") or p.run_id)
        p.session_id = str(payload.get("session_id", "") or "")
        p.task_id = str(payload.get("task_id", "") or "")
        p.goal = str(payload.get("goal", "") or "")
        p.expect_change = payload.get("expect_change")
        p.required_checks = list(payload.get("required_checks") or [])
        p.allow_test_changes = bool(payload.get("allow_test_changes", False))
        p.started_at = float(payload.get("started_at", 0.0) or 0.0)
        p.pid = int(payload.get("pid", 0) or 0)
        p.budget_limits = dict(payload.get("budget") or {})
        p.baseline = payload.get("baseline") or None
        p.user_dirty_paths = list(payload.get("user_dirty_paths") or [])
        p.resumed_from = str(payload.get("resumed_from", "") or "")
        return
    if kind == "run_finished":
        p.finished = dict(payload)
        return
    if iteration > p.iteration:
        p.iteration = iteration
    if kind == "tool_call":
        _note_call(p, payload, iteration, seq)
    elif kind == OP_STARTED:
        op = _op(p, str(payload.get("op_id", "") or ""))
        op.started = dict(payload)
        op.seq_started = seq
        op.tool = op.tool or str(payload.get("tool", "") or "")
        op.iteration = op.iteration or iteration
    elif kind in ("tool_result", "tool_error"):
        op = _op_for_result(p, payload, iteration)
        if op is not None:
            op.result = dict(payload)
            op.seq_result = seq
            _apply_effects(p, op)
            meta = payload.get("tool_meta") or {}
            if meta.get("rejected"):
                _note_refusal(p, op.tool, USER_REJECTED, str(payload.get("error", "") or "rejected"), "user")
    elif kind == "tool_skipped":
        op = _op(p, str(payload.get("tool_call_id", "") or ""))
        op.tool = op.tool or str(payload.get("tool_name", "") or "")
        code = str(payload.get("code", "") or "")
        if code == UNATTENDED:
            pass  # nobody was asked: on a resume the permission step asks
        elif code in (USER_REJECTED, POLICY_DENIED):
            op.skipped = dict(payload)
            op.seq_skipped = seq
            _note_refusal(p, op.tool, code, str(payload.get("reason", "") or ""),
                          "user" if code == USER_REJECTED else "policy")
        else:
            op.skipped = dict(payload)
            op.seq_skipped = seq
    elif kind == "budget_updated":
        used = payload.get("used")
        if isinstance(used, dict):
            p.budget_used.update({k: used[k] for k in p.budget_used if k in used})
        if isinstance(payload.get("stall"), dict):
            p.stall = dict(payload["stall"])
    elif kind == "verification_result":
        p.verification.setdefault(iteration, []).append(dict(payload))
    elif kind == "baseline_result":
        key = f"{payload.get('task_id', '')}@{payload.get('project', '') or '.'}"
        if payload.get("task_id") == KEPT_TESTS:  # one entry, filled file by file; the first record counts
            tests = {**(payload.get("tests") or {}), **((p.baselines.get(key) or {}).get("tests") or {})}
            p.baselines[key] = {"task_id": KEPT_TESTS, "project": "", "status": "recorded", "tests": tests}
            return
        earlier = (p.baselines.get(key) or {}).get("failing", []) if payload.get("task_id") == "lint" else []
        p.baselines[key] = {k: payload.get(k) for k in
                            ("task_id", "project", "status", "reason", "error_message", "failing", "signature")}
        # one lint entry per project, taken file by file
        p.baselines[key]["failing"] = list(dict.fromkeys(earlier + list(payload.get("failing_tests") or [])))


def recover(events, run_id: str = "") -> Progress:
    """The progress of *run_id* from its events: from its last checkpoint,
    plus everything logged after that — "按事件补齐进度"."""
    mine = [e for e in events if not run_id or _parts(e)[3] == run_id]
    last = next((e for e in reversed(mine) if _parts(e)[0] == RUN_CHECKPOINT), None)
    p = Progress.from_checkpoint(_parts(last)[1]) if last is not None else Progress()
    if not p.run_id:
        p.run_id = run_id
    limit = _parts(last)[2] if last is not None else -1
    by_seq = {_parts(e)[2]: e for e in mine}

    def details(op: OpRecord) -> None:
        """What the checkpoint does not carry: parameters, targets, results."""
        for seq, kind in ((op.seq_call, "tool_call"), (op.seq_started, OP_STARTED)):
            e = by_seq.get(seq)
            if e is not None and _parts(e)[0] == kind:
                if kind == "tool_call":
                    _note_call(p, _parts(e)[1], op.iteration, seq)
                else:
                    op.started = dict(_parts(e)[1])
        if op.seq_result >= 0 and op.result == {}:
            e = by_seq.get(op.seq_result)
            if e is not None:
                op.result = dict(_parts(e)[1])

    for e in mine:
        kind, _payload, seq, _r, _i = _parts(e)
        if kind == RUN_CHECKPOINT:
            continue
        if last is not None and 0 <= seq <= limit:
            if kind == "run_started":  # identity is always taken from the start
                fold_event(p, e)
            continue
        fold_event(p, e)
    for op in list(p.ops.values()):
        details(op)
        if op.started == {"targets": []} and op.seq_started < 0:
            op.started = None
    # the checkpoint's own line is an event of the run too
    p.last_event_seq = max([p.last_event_seq] + [s for s in (_parts(e)[2] for e in mine) if s >= 0])
    return p


# ---------------------------------------------------------------------------
# what the log + the disk say together
# ---------------------------------------------------------------------------


def _target_state(root: str, t: dict) -> str:
    current = disk_digest(root, t["path"])
    if current == t.get("before", ""):
        return "unchanged"
    if t.get("content") and verify_content(root, t["path"], t["content"]):
        return "landed"
    return "other"


def classify(op: OpRecord, root: str) -> str:
    """Which of the four things is true of an operation that has no result."""
    if op.result is not None:
        return "done"
    if op.skipped is not None:
        return "refused"
    if op.started is None:
        return "awaiting" if op.tool else ""
    if not op.started.get("verifiable"):
        return "unknown"  # a shell command: its outcome is never verified, only asked about
    states = [_target_state(root, t) for t in op.targets]
    if not states:
        return "unknown"
    if all(s == "unchanged" for s in states):
        return "not_started"
    if all(s == "landed" for s in states):
        return "recorded"
    return "unknown"


@dataclass
class RecoveryPlan:
    """What the next process found, and what it may do about it."""

    progress: Progress
    checkpoint_seq: int = -1
    tail: list[int] = field(default_factory=list)  # events logged after the checkpoint
    completed: list[dict] = field(default_factory=list)  # result recorded
    recorded: list[dict] = field(default_factory=list)  # started, landed, verified by digest
    not_started: list[dict] = field(default_factory=list)  # started, nothing happened
    awaiting_approval: list[dict] = field(default_factory=list)  # intent only: ask again
    unknown: list[dict] = field(default_factory=list)  # cannot be verified: never re-run on its own
    refused: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    external_changes: list[dict] = field(default_factory=list)
    index_changes: list[dict] = field(default_factory=list)
    user_files: list[dict] = field(default_factory=list)
    verification: list[dict] = field(default_factory=list)
    # the workspace the plan was built for
    root: str = ""
    # path -> {digest, action}: what the task has on disk and may keep —
    # what the ledger of a resumed attempt starts from
    versions: dict[str, dict] = field(default_factory=dict)

    @property
    def run_id(self) -> str:
        return self.progress.run_id

    @property
    def task_id(self) -> str:
        return self.progress.task_id

    @property
    def goal(self) -> str:
        return self.progress.goal

    def pending(self, rerun: tuple[str, ...] = ()) -> list[dict]:
        """The operations the resumed round is issued, in the order they were
        intended.  ``rerun`` names shell operations the user explicitly asked
        to run again; they get a new operation id (``<old>~rerun``), so the
        journal keeps the first attempt apart from the second."""
        chosen = [dict(e, op_id=f"{e['op_id']}~rerun", retry_of=e["op_id"])
                  for e in self.unknown if e["op_id"] in rerun]
        issued = self.awaiting_approval + self.not_started + self.recorded + chosen
        # by the intent's place in the log — not by iteration: an intent is
        # logged with the model call's round, a start with the round after it
        return sorted(issued, key=lambda e: e.get("seq_call", -1) if e.get("seq_call", -1) >= 0 else 10 ** 9)

    def dropped(self, rerun: tuple[str, ...] = ()) -> list[dict]:
        """Operations that are NOT carried into the resumed round."""
        return [e for e in self.unknown if e["op_id"] not in rerun]

    def left_on_disk(self) -> dict[str, dict]:
        """The task's files that are verified to be on disk exactly as the
        task wrote them: ``{path: {digest, action}}`` — the completed writes
        that are still as written plus the ones that landed before the
        process ended.  What a resumed attempt's ledger starts from and
        what the interrupted attempt's closing record names."""
        left = dict(self.versions)
        for entry in self.recorded:
            op = self.progress.ops.get(entry["op_id"])
            for t in (op.targets if op is not None else []):
                left[t["path"]] = {"digest": disk_digest(self.root, t["path"]),
                                   "action": "created" if not t.get("before") else "modified"}
        return left

    def authorized(self) -> dict[str, str]:
        """op_id -> params digest of operations whose start was recorded:
        they had been approved, and that approval covers exactly these
        arguments."""
        return {e["op_id"]: e["params_digest"] for e in self.not_started + self.recorded}

    def questions(self) -> list[dict]:
        """Operations nobody can verify: the user decides, each one explicitly."""
        return [e for e in self.unknown if e.get("command")]

    def remaining(self) -> dict:
        limits = self.progress.budget_limits or {}
        used = self.progress.budget_used
        out = {}
        for name, key in (("model_calls", "max_model_calls"), ("tool_calls", "max_tool_calls")):
            limit = limits.get(key)
            out[name] = [used.get(name, 0), limit]
        limit = limits.get("max_seconds")
        out["seconds"] = [round(float(used.get("seconds", 0.0)), 3), limit]
        return out


def _entry(op: OpRecord) -> dict:
    return {"op_id": op.op_id, "tool": op.tool, "iteration": op.iteration, "paths": op.paths,
            "params_digest": op.params_digest, "params": op.params,
            "seq_call": op.seq_call, "seq_started": op.seq_started, "seq_result": op.seq_result,
            "command": (op.params or {}).get("command", "") if op.tool == "run_shell" else ""}


def build_plan(root: str, events, run_id: str) -> RecoveryPlan:
    """Compare what the log says with what is on disk now."""
    p = recover(events, run_id)
    root = os.path.abspath(root)
    plan = RecoveryPlan(progress=p, root=root)
    checkpoints = [e for e in events if _parts(e)[0] == RUN_CHECKPOINT
                   and (not run_id or _parts(e)[3] == run_id)]
    if checkpoints:
        plan.checkpoint_seq = _parts(checkpoints[-1])[2]
    plan.tail = [s for s in (_parts(e)[2] for e in events
                             if not run_id or _parts(e)[3] == run_id) if s > plan.checkpoint_seq]

    # Who wrote each path last.  An earlier write of the same file in the
    # same run is history: a later operation superseded it, so it is neither
    # "still as written" nor "changed since".
    writer: dict[str, int] = {}
    for op in p.ops.values():
        seq = op.seq_result if op.result is not None else op.seq_started
        if seq >= 0:
            for path in op.paths:
                writer[path] = max(writer.get(path, -1), seq)

    def conflict(path: str, recorded: str, current: str, about: str, tool: str) -> None:
        if not any(c["path"] == path for c in plan.conflicts):
            plan.conflicts.append({"path": path, "recorded": recorded, "current": current,
                                   "about": about, "tool": tool})

    for op in p.ops.values():
        state = classify(op, root)
        entry = _entry(op)
        if state == "done":
            reused, conflicted, kept, on_disk = [], [], {}, {}
            for e in op.effects:
                if e.get("action") not in ("created", "modified", "deleted") or not e.get("path"):
                    continue
                path = e["path"]
                if op.seq_result < writer.get(path, -1):
                    continue  # written again later in this run
                current = disk_digest(root, path)
                on_disk[path] = current
                if current == str(e.get("after", "") or ""):
                    reused.append(path)
                    kept[path] = {"digest": current, "action": e["action"]}
                else:
                    conflicted.append(path)
                    conflict(path, e.get("after", ""), current, op.op_id, op.tool)
            entry["reused"], entry["conflicted"], entry["on_disk"] = reused, conflicted, on_disk
            plan.completed.append(entry)
            plan.versions.update(kept)
        elif state == "recorded":
            plan.recorded.append(entry)
        elif state == "not_started":
            plan.not_started.append(entry)
        elif state == "awaiting":
            plan.awaiting_approval.append(entry)
        elif state == "refused":
            plan.refused.append(entry)
        else:
            entry["verifiable"] = bool((op.started or {}).get("verifiable"))
            for t in op.targets:
                if op.seq_started < writer.get(t["path"], -1):
                    continue
                if _target_state(root, t) == "other":
                    conflict(t["path"], t.get("before", ""), disk_digest(root, t["path"]), op.op_id, op.tool)
            plan.unknown.append(entry)

    # the user's own work: what was uncommitted when the run started, and
    # what changed since that the run does not account for
    now = None
    if p.baseline and p.baseline.get("git"):
        before = WorkspaceBaseline.from_dict(p.baseline)
        try:
            now = workspace_baseline.capture(root, sorted(set(before.changed_paths()) | set(p.versions) | set(writer)))
        except Exception:
            now = None
        if now is not None:
            for change in workspace_baseline.delta(before, now):
                path = change["path"]
                if path in p.versions or path in writer:
                    continue  # a file of the run's own — the conflicts above say whether it changed
                was, now_view = change["was"] or {}, change["now"] or {}
                if was.get("worktree", "") != now_view.get("worktree", ""):
                    plan.external_changes.append({
                        "path": path, "was": was.get("worktree", ""), "now": now_view.get("worktree", ""),
                        "category_before": was.get("category", ""), "category_after": now_view.get("category", ""),
                    })
            plan.index_changes = workspace_baseline.index_changes(before, now)
            changed = {c["path"] for c in plan.external_changes} | {c["path"] for c in plan.conflicts}
            plan.user_files = [
                {"path": path, "category": category, "changed_since_the_run_started": path in changed}
                for path, (category, _version) in sorted(before.files().items())
                if category in workspace_baseline.CATEGORIES
            ]
    # what an earlier attempt of the same task left on disk that no operation
    # of this one explains (carried over by an earlier resume)
    files_now = now.files() if now is not None else {}
    for path, digest in p.versions.items():
        if path in plan.versions or path in writer:
            continue
        current = disk_digest(root, path)
        if current != digest:
            conflict(path, digest, current, "", "")
        else:
            version = files_now.get(path, ("", None))[1]
            plan.versions[path] = {"digest": current,
                                   "action": "modified" if version is not None and version.head else "created"}
    plan.verification = p.rounds()
    return plan


def recovered_observation(op: OpRecord, root: str) -> dict:
    """The result of an operation that landed before the process ended: what
    the digest check found, written as the tool would have reported it."""
    effects = []
    for t in op.targets:
        current = disk_digest(root, t["path"])
        action = "unchanged" if current == t.get("before", "") else ("created" if not t.get("before") else "modified")
        effects.append({"action": action, "path": t["path"], "before": t.get("before", ""), "after": current,
                        "tool": op.tool})
    what = ", ".join(e["path"] for e in effects) or op.tool
    return {
        "tool_name": op.tool, "success": True, "rejected": False, "error": "",
        "params": op.params, "error_type": "",
        "output": f"{op.tool} {what}: the write had already landed when the process ended; "
                  f"verified by digest and not repeated.",
        "summary": f"{op.tool} {what} landed before the interruption (verified by digest)",
        "recommended_next": "", "files": [e["path"] for e in effects], "effects": effects,
        "tool_call_id": op.op_id, "recovered": True,
    }


# ---------------------------------------------------------------------------
# what people are told
# ---------------------------------------------------------------------------


def _short(digest: str | None) -> str:
    return digest[:12] if digest else "-"


def _what(entry: dict) -> str:
    name = entry.get("command") or ", ".join(entry.get("paths") or []) or ""
    return f"{entry['tool']} {name}".strip()


def report_lines(plan: RecoveryPlan) -> list[str]:
    """The recovery report: completed steps, pending actions, the remaining
    budget and the conflicts — all from the log and the disk, nothing else."""
    p = plan.progress
    out = [
        f"Interrupted task {p.task_id} (run {plan.run_id}, session {p.session_id}) — goal: {p.goal}",
        f"  stopped after iteration {p.iteration} at event seq {p.last_event_seq}"
        + (f" (checkpoint covers seq {plan.checkpoint_seq}; {len(plan.tail)} event(s) after it were applied)"
           if plan.checkpoint_seq >= 0 else " (no checkpoint was written; the whole log was replayed)"),
    ]
    out.append(f"  completed steps ({len(plan.completed)}):")
    for e in plan.completed:
        on_disk = e.get("on_disk") or {}
        out.append(f"    - {_what(e)} — result recorded"
                   + (", as the run left it: " + ", ".join(f"{p} ({_short(on_disk.get(p))})" for p in e["reused"])
                      if e.get("reused") else "")
                   + (f", changed since: {', '.join(e['conflicted'])}" if e.get("conflicted") else ""))
    pending = ([("waiting for approval — it will be asked again", e) for e in plan.awaiting_approval]
               + [("authorized, nothing was written — runs once now", e) for e in plan.not_started]
               + [("write landed before the process ended (verified by digest) — recorded, not repeated", e)
                  for e in plan.recorded]
               + [("outcome unknown — NOT re-run unless you say so", e) for e in plan.unknown])
    out.append(f"  pending actions ({len(pending)}):")
    for how, e in pending:
        out.append(f"    - {_what(e)}: {how}")
    for e in plan.refused:
        out.append(f"    - {_what(e)}: refused before the interruption ({e['tool']}); stays refused")
    remaining = plan.remaining()
    def pair(name: str) -> str:
        used, limit = remaining[name]
        shown = f"{used:.0f}" if isinstance(used, float) else str(used)
        return f"{shown}/{limit if limit is not None else 'default'}"
    out.append(f"  remaining budget: model calls {pair('model_calls')}, tool calls {pair('tool_calls')}, "
               f"time {pair('seconds')} s — what the interrupted attempt used is not given back")
    out.append(f"  conflicts ({len(plan.conflicts)}):")
    for c in plan.conflicts:
        out.append(f"    - {c['path']}: changed since the run last saw it (recorded {_short(c['recorded'])}, "
                   f"now {_short(c['current'])}, about {c['tool']}) — the current content is kept, nothing is overwritten")
    if plan.user_files:
        out.append(f"  your uncommitted files, kept and not touched ({len(plan.user_files)}): "
                   + ", ".join(f"{f['path']} ({f['category']})" for f in plan.user_files))
    if plan.external_changes:
        out.append(f"  changed outside the run since it started ({len(plan.external_changes)}): "
                   + ", ".join(f"{c['path']} ({_short(c['was'])} → {_short(c['now'])})" for c in plan.external_changes))
    if plan.index_changes:
        out.append(f"  staging area changed since the run started ({len(plan.index_changes)}): "
                   + ", ".join(c["path"] for c in plan.index_changes) + " — left as it is")
    return out


def brief_text(plan: RecoveryPlan, *, rerun: tuple[str, ...] = ()) -> str:
    """What the model is told at the start of a resumed attempt."""
    p = plan.progress
    lines = [
        f"[Recovery] This attempt continues the task after the previous one (run {plan.run_id}) was "
        f"interrupted after iteration {p.iteration}. Work already on disk counts — do not repeat it.",
    ]
    if plan.completed:
        lines.append("Already done: " + "; ".join(
            f"{_what(e)}" + ("" if not e.get("conflicted") else f" (later changed outside the run: {', '.join(e['conflicted'])})")
            for e in plan.completed))
    if plan.recorded:
        lines.append("Done before the interruption and verified by digest (not repeated): "
                     + "; ".join(_what(e) for e in plan.recorded))
    handled = plan.not_started + [e for e in plan.awaiting_approval if e["tool"] not in ("write_file", "edit_file")]
    if handled:
        lines.append("Carried out now under the earlier decision: " + "; ".join(_what(e) for e in handled))
    dropped = plan.dropped(rerun)
    if dropped:
        lines.append("NOT carried out — its outcome could not be verified after the interruption, so it was not "
                     "re-run: " + "; ".join(_what(e) for e in dropped))
    if plan.conflicts:
        lines.append("Files changed outside the run after the interruption — their current content is the user's; "
                     "re-read before editing: " + ", ".join(dict.fromkeys(c["path"] for c in plan.conflicts)))
    if plan.external_changes:
        lines.append("Other files changed outside the run since it started (left alone): "
                     + ", ".join(c["path"] for c in plan.external_changes))
    return "\n".join(lines)
