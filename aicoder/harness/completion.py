"""Completion judge (W2 / H06, repair loop W3 / H09).

``evaluate_completion`` is a pure function: it takes a plain snapshot of one
run (:class:`RunView`) and returns a :class:`CompletionVerdict` — either
``running`` (the loop may continue, with a message for the model) or a
terminal status.  Every exit edge of the graph goes through it before the
finalize step, which only outputs and archives.

What counts as success is evidence, never the model's say-so:

* a required check counts only for the file version it actually looked at
  (``result.files == {path: sha256}``); a file rewritten afterwards has no
  evidence until it is checked again
* a check that did not run (refused, missing interpreter, timeout) is not a
  pass
* a shell command may have changed anything, so an unknown change scope is
  never reported as verified
* a changed file that no required check speaks about (``.go``, a config
  file) was not verified, and is never reported as if it had been; only
  documents need no check
* a change that was required but never made is not a success, however the
  run ended

The decision table of docs/harness-roadmap.md §W2, evaluated top to bottom:

    user cancelled                          -> cancelled
    fatal error / tool error limit          -> failed
    a budget ran out before the model
    finished                                -> budget_exhausted
    requirement satisfied with evidence     -> succeeded
    a key operation was refused             -> blocked
    a required check fails, repairs left    -> running   (nudge: repair)
    no change yet, reminders left           -> running   (nudge: change it)
    asked to change, the model ends with
    DECLINE_MARKER and somebody is there    -> succeeded (answered)
    evidence missing / stale / scope
    unknown / no check for a changed file   -> unverified
    required check still failing            -> failed
    change required, never made             -> failed

W3 — the repair loop is bounded and not blind:

* a required check that failed for the ENVIRONMENT (Maven not installed,
  dependencies unresolved) is "evidence missing": ``unverified`` at once, and
  it never costs a repair round — nothing in the code could fix it
* a failing test that was ALREADY failing before the run (a baseline is
  taken before the first write) is labelled pre-existing.  It is still
  reported to the model — the task may be to fix it — but what is left at
  the end is named for what it is (``preexisting_failures``), not blamed on
  the change
* at most ``max_repair_rounds`` repairs after the first failed version
* the SAME failure on an UNCHANGED workspace is a blind retry: the loop
  stops early instead of spending the remaining rounds

W4 / H10 — the budget is checked before it is spent, so a run that is cut
off never gets to "succeeded" by accident, and never gets a reminder it
cannot pay for.  ``RunView.budget_stop`` names the dimension that refused
(``model_calls``, ``tool_calls``, ``time``, ``stalled``); the status is
``budget_exhausted`` and the finish reason says which one.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from ..modes.config import get_mode_config
from ..verification.planner import _detail, _failure_summary, _scope, format_failures
from ..verification.project import (
    TEST_CHECKS,
    ALL_DEFAULT_REQUIRED_CHECKS,
    CHECK_APPLIES_TO,
    check_applies,
    is_document,
)
from .result import RunStatus

__all__ = ["CHECK_APPLIES_TO", "check_applies", "TaskSpec", "CompletionPolicy", "RunView", "CompletionVerdict",
           "BUDGET_DIMENSIONS", "BUDGET_FINISH_REASONS", "evaluate_completion", "preexisting_only",
           "repair_key", "status_line"]


# ---------------------------------------------------------------------------
# What the task requires
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskSpec:
    """What the task requires — declared by whoever starts the run.

    The model never gets to lower these: the spec is captured when the run
    starts and the graph cannot change it.
    """

    goal: str = ""
    expect_change: bool | None = None  # None -> derived from the mode
    required_checks: tuple[str, ...] | None = None  # None -> policy default
    # W4 / H10: this run's budget (harness.budget.RunBudget); None -> the
    # coder's budget, else the default
    budget: Any = None

    def resolved(self, mode: str, policy: "CompletionPolicy | None" = None) -> tuple[bool, tuple[str, ...]]:
        """(expect_change, required_checks) with mode-derived defaults.

        act mode asks for implementation, so a run there is expected to
        change something; the read-only modes (sniff / plan) are not.
        The default required checks are the union of what each project kind
        needs; each of them only speaks about its own kind's files.
        """
        policy = policy or CompletionPolicy()
        expect = self.expect_change
        if expect is None:
            expect = get_mode_config(mode).editable
        return bool(expect), tuple(self.required_checks or policy.default_required_checks)


@dataclass(frozen=True)
class CompletionPolicy:
    max_repair_rounds: int = 2  # repairs after the first failed version before "failed"
    max_nudges: int = 1  # "you have changed nothing" reminders before the judge stops the run
    default_required_checks: tuple[str, ...] = ALL_DEFAULT_REQUIRED_CHECKS
    # A model that, asked to make the change, ends with DECLINE_MARKER ends
    # an attended run as "answered". Never an unattended one: a task nobody
    # watches that changed nothing has not been done, whatever the model says.
    accept_decline: bool = True


# ---------------------------------------------------------------------------
# Inputs and output
# ---------------------------------------------------------------------------


@dataclass
class RunView:
    """Plain snapshot of one run — enough to judge it, no live objects."""

    mode: str = "act"
    expect_change: bool | None = None  # None: the run declared no requirement
    required_checks: tuple[str, ...] = ()
    changed_files: dict[str, str] = field(default_factory=dict)  # path -> digest after the last write
    on_disk: dict[str, str] = field(default_factory=dict)  # path -> digest now ("" = gone)
    unresolved_changes: int = 0
    # Shell commands whose visible changes are all in ``changed_files``: no
    # obstacle to success, but the reader is told what was not checked.
    unseen_commands: int = 0
    # Test files from before the run that it altered (not: added tests to).
    altered_tests: list[str] = field(default_factory=list)
    allow_test_changes: bool = False  # said by whoever started the run
    checks: list[dict] = field(default_factory=list)  # verification results, in order
    repair_rounds: int = 0  # verification rounds that had a failed required check
    rejections: list[dict] = field(default_factory=list)  # {tool_name, reason, by}
    model_finished: bool = False  # the model stopped calling tools
    loops_used: int = 0
    max_loops: int = 0
    nudges_used: int = 0
    halted: bool = False  # recovery asked to halt: no more second chances
    tool_error_limit: bool = False
    error: str = ""
    cancelled: bool = False
    # W3
    baselines: dict[str, dict] = field(default_factory=dict)  # "task@project" -> pre-run test result
    last_change: list[dict] = field(default_factory=list)  # effects of the latest changing tool call
    repair_key: str = ""  # the failure the previous judge pass already asked to repair
    # W4 / H10: the dimension that refused to go on ("" while the budget holds)
    budget_stop: str = ""
    budget_used: dict[str, Any] = field(default_factory=dict)  # {"model_calls": [used, limit], ...}
    stall_action: str = ""  # what the model kept repeating
    stall_repeats: int = 0
    # Whether somebody can answer for this run (False behind a terminal, as
    # in ``aicoder exec``), and whether — asked to make the change — the
    # model said the request needs none (see :data:`DECLINE_MARKER`).
    unattended: bool = False
    declined_change: bool = False


#: The line the model ends its reply with, after the reminder, when the
#: request needs no change to the code. Act mode asks for a change by
#: default (W2); with a real model a greeting then became a hunt for
#: something to edit (2026-12-22), so the reminder offers this way out.
DECLINE_MARKER = "NO_CHANGE_NEEDED"
#: At the end of the reply.  Asked for on a line of its own, but a model may
#: glue it to its last sentence (seen live, 2026-12-24).
_DECLINE_END = re.compile(rf"(?<![A-Za-z0-9_`'\"]){DECLINE_MARKER}\s*\Z")


def ends_with_decline(text: str) -> bool:
    return bool(_DECLINE_END.search(text or ""))


def without_decline_marker(text: str) -> str:
    """The reply as the user sees it: the marker was for the judge."""
    return _DECLINE_END.sub("", text).rstrip() if ends_with_decline(text) else text


#: Finish reason of a run that a budget stopped, by dimension.  The model-call
#: cap keeps W2's name: it IS the loop budget.
BUDGET_FINISH_REASONS: dict[str, str] = {
    "model_calls": "loops_exhausted",
    "tool_calls": "tool_calls_exhausted",
    "time": "time_exhausted",
    "stalled": "stalled",
}

#: The other way round: which budget a finish reason names.
BUDGET_DIMENSIONS: dict[str, str] = {reason: dim for dim, reason in BUDGET_FINISH_REASONS.items()}


@dataclass
class CompletionVerdict:
    status: RunStatus
    finish_reason: str  # stable machine-readable code
    reason: str  # human-readable explanation
    unmet: list[str] = field(default_factory=list)  # what is missing
    evidence: list[dict] = field(default_factory=list)  # checks about the final versions
    nudge: str = ""  # message for the model when status == "running"
    repair_key: str = ""  # set on a repair nudge: recognises the same failure next time

    @property
    def running(self) -> bool:
        return self.status == "running"

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "finish_reason": self.finish_reason,
            "reason": self.reason,
            "unmet": list(self.unmet),
            "evidence": [dict(e) for e in self.evidence],
            "repair_key": self.repair_key,
        }


# ---------------------------------------------------------------------------
# Evidence about the final versions
# ---------------------------------------------------------------------------


@dataclass
class _Evidence:
    passed: list[dict] = field(default_factory=list)
    failing: list[dict] = field(default_factory=list)
    not_run: list[dict] = field(default_factory=list)  # about the final version, but no verdict
    missing: list[str] = field(default_factory=list)  # "syntax_check a.py"
    stale: list[str] = field(default_factory=list)

    def summary(self) -> list[dict]:
        """What is known about the final versions — passes, failures, and
        the checks that did not run (with why), so a reader sees the missing
        evidence next to the present one."""
        seen: set[tuple] = set()
        out: list[dict] = []
        for c in self.passed + self.failing + self.not_run:
            key = (c.get("task_id"), c.get("status"), tuple(sorted((c.get("files") or {}).items())))
            if key in seen:
                continue
            seen.add(key)
            entry = {
                "task_id": c.get("task_id", ""),
                "status": c.get("status", ""),
                "required": bool(c.get("required", True)),
                "exit_code": c.get("exit_code"),
                "reason": c.get("reason", ""),
                "files": dict(c.get("files") or {}),
                "reused": bool(c.get("reused", False)),
            }
            if c.get("status") == "failed":
                # what failed, for the final report — bounded
                entry["failures"] = [dict(f) for f in (c.get("failures") or [])[:20]]
                entry["preexisting"] = list(c.get("preexisting") or [])
            out.append(entry)
        return out


def _final_evidence(view: RunView, required: tuple[str, ...]) -> _Evidence:
    """For every changed file and applicable required check, the newest result
    computed on the file's *final* version — or why there is none.

    One result usually speaks about several files; it is counted once."""
    ev = _Evidence()
    seen: set[tuple] = set()

    def once(bucket: list[dict], c: dict) -> None:
        key = (c.get("task_id"), c.get("status"), tuple(sorted((c.get("files") or {}).items())))
        if key not in seen:
            seen.add(key)
            bucket.append(c)

    for path, written in sorted(view.changed_files.items()):
        # Probed: what is on disk now ("" = gone).  Not probed: the ledger.
        current = view.on_disk[path] if path in view.on_disk else written
        for check_id in required:
            if not check_applies(check_id, path):
                continue
            label = f"{check_id} {path}"
            same_version = [
                c for c in view.checks
                if c.get("task_id") == check_id and current
                and (c.get("files") or {}).get(path) == current
            ]
            any_version = any(
                c.get("task_id") == check_id and path in (c.get("files") or {})
                for c in view.checks
            )
            if same_version:
                last = same_version[-1]
                if last.get("status") == "passed":
                    once(ev.passed, last)
                elif last.get("status") == "failed":
                    once(ev.failing, last)
                else:  # skipped / errored on this very version
                    ev.missing.append(label)
                    once(ev.not_run, last)
            elif any_version:
                ev.stale.append(label)  # checked before, but on another version
                once(ev.not_run, _no_evidence(check_id, path, current, "stale"))
            else:
                ev.missing.append(label)
                once(ev.not_run, _no_evidence(check_id, path, current, "missing"))
    return ev


def _no_evidence(check_id: str, path: str, current: str, why: str) -> dict:
    return {
        "task_id": check_id, "status": why, "required": True, "exit_code": None,
        "reason": f"no result for this version ({why})", "files": {path: current}, "reused": False,
    }


def _describe(c: dict) -> str:
    files = ", ".join(sorted((c.get("files") or {})))
    return f"{c.get('task_id', 'check')} {files}".strip()


def _diagnostics(results: list[dict], limit: int = 600) -> str:
    lines: list[str] = []
    for c in results:
        detail = (c.get("output_preview") or c.get("error_message") or "no output").strip()
        if len(detail) > limit:
            detail = detail[:limit] + "..."
        lines.append(f"- {_describe(c)}: {detail}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The repair loop
# ---------------------------------------------------------------------------


def preexisting_only(check: dict) -> bool:
    """A failed test check whose every failing test was already failing
    before the run — the change is not what broke them."""
    failures = check.get("failures") or []
    known = check.get("preexisting") or []
    return bool(failures) and all(f.get("test") in known for f in failures)


def repair_key(view: RunView, failing: list[dict]) -> str:
    """"The same failure on an unchanged workspace": the failing checks with
    their failure signatures, and the version of every changed file."""
    checks = sorted(
        f"{c.get('task_id')}|{c.get('signature') or _detail(c, 200)}|"
        f"{sorted((c.get('files') or {}).items())}"
        for c in failing
    )
    return hashlib.sha1(repr((checks, sorted(view.changed_files.items()))).encode("utf-8")).hexdigest()[:16]


def _failed_names(failing: list[dict], limit: int = 5) -> str:
    names: list[str] = []
    for c in failing:
        tests = [f.get("test") for f in (c.get("failures") or []) if f.get("kind") in ("failed", "error")]
        names += tests or [_failure_summary(c) or _describe(c)]
    shown = ", ".join(names[:limit])
    return shown + (f" 等 {len(names)} 项" if len(names) > limit else "")


def _repair_nudge(view: RunView, failing: list[dict], policy: CompletionPolicy) -> str:
    granted = max(1, min(view.repair_rounds, policy.max_repair_rounds))
    lines = [
        "Required checks still FAIL on the current version of the files you "
        f"changed. This is repair round {granted} of at most {policy.max_repair_rounds}."
    ]
    for c in failing:
        where = " ".join(sorted((c.get("files") or {})))
        head = f"- {c.get('task_id', 'check')} {where}".rstrip() + _scope(c)
        if not c.get("failures"):
            lines += ["", f"{head}: {_detail(c)}"]
            continue
        lines += ["", f"{head}: {_failure_summary(c)}", format_failures(c)]
    if view.last_change:
        lines += ["", "Last change: " + ", ".join(
            f"{e.get('tool') or 'tool'} {e.get('path')}" for e in view.last_change[:5]
        )]
    if not view.allow_test_changes and any(c.get("task_id") in TEST_CHECKS for c in failing):
        lines += ["", "Fix the code, not the tests: a run that alters existing tests does not count as "
                      "succeeded. If a test itself is wrong, say so and leave it."]
    lines += ["", "Fix these now. Do not report the task as complete until the checks pass."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The judge
# ---------------------------------------------------------------------------


def evaluate_completion(view: RunView, policy: CompletionPolicy | None = None) -> CompletionVerdict:
    """Decide whether the run may end as a success, may continue, or ends
    for another reason."""
    policy = policy or CompletionPolicy()
    required = tuple(view.required_checks or ())
    ev = _final_evidence(view, required)

    if view.cancelled:
        return _end(view, "cancelled", "user_cancelled", "运行被用户取消。", ev)
    if view.error:
        return _end(view, "failed", "runtime_error", f"运行出错，未能完成：{view.error}", ev)
    if view.tool_error_limit:
        return _end(view, "failed", "tool_error_limit", "工具连续失败达到上限，运行停止。", ev)

    changed = dict(view.changed_files)
    never_changed = bool(view.expect_change) and not changed
    scope_unknown = view.unresolved_changes > 0
    # Changed files no required check says anything about: a document has
    # nothing to verify, everything else is a change nobody looked at.
    unchecked = [p for p in sorted(changed) if not any(check_applies(c, p) for c in required)]
    documents = [p for p in unchecked if is_document(p)]
    unchecked = [p for p in unchecked if not is_document(p)]
    # Asked to make the change, the model said the request needs none. That
    # is an answer where somebody can see it; where nobody can (a task
    # submitted to `aicoder exec`, a benchmark run) it changes nothing. And
    # only when "no change" was the one thing wrong: with a refused operation
    # the run is decided by that refusal, as before.
    declined = (
        never_changed and view.declined_change and policy.accept_decline
        and not view.unattended and not view.rejections
    )

    def unmet_items() -> list[str]:
        items: list[str] = []
        if never_changed and not declined:
            items.append("要求修改代码，但没有任何有效变更")
        items += [f"必需检查未通过：{_describe(c)}" for c in ev.failing]
        items += [f"证据已失效，需要重验：{x}" for x in ev.stale]
        items += [f"缺少检查证据：{x}" for x in ev.missing]
        items += [f"没有适用的必需检查：{p}" for p in unchecked]
        if not view.allow_test_changes:
            items += [f"改动了原有测试：{p}" for p in view.altered_tests]
        # A check that could not run says why — a missing environment is not
        # something a code change can fix, and the reader must see that.
        items += [
            f"检查未能运行：{_describe(c)} — {c.get('error_message') or c.get('reason')}"
            for c in ev.not_run
            if c.get("status") in ("skipped", "error") and not str(c.get("reason", "")).startswith("no result")
        ]
        if scope_unknown:
            # A shell command — or an operation the process was interrupted
            # on, whose outcome could not be verified (W5); the count is of
            # operations, not of shell commands.
            items.append(f"{view.unresolved_changes} 项操作的变更范围未知（Shell 命令，或结果无法核实的中断操作）")
        return items

    # The model was cut off, so it never said it was done — whatever is on
    # disk cannot be called a completed task, even if it passes its checks.
    budget_cut = (not view.model_finished) and view.max_loops > 0 and view.loops_used >= view.max_loops
    stop = view.budget_stop or ("model_calls" if budget_cut else "")
    if stop:
        unmet = unmet_items()
        tail = "已改动文件的证据齐全，可人工复核后提交。" if not unmet else "任务未完成。"
        return _end(
            view, "budget_exhausted", BUDGET_FINISH_REASONS.get(stop, "budget_exhausted"),
            _budget_reason(view, stop, tail),
            ev, unmet=unmet,
        )

    unseen = (
        f"运行过 {view.unseen_commands} 条 Shell 命令，Git 看不到的影响（被忽略的文件、工作区外）未核实。"
        if view.unseen_commands else ""
    )
    if declined and not unmet_items():
        return _end(view, "succeeded", "answered", "模型说明这次请求不需要改动代码；没有文件被改。" + unseen, ev)

    if not unmet_items():
        if changed and len(documents) == len(changed):
            return _end(view, "succeeded", "documents_only",
                        f"只改动了文档，没有适用的检查，内容未经检查：{_names(documents)}。" + unseen, ev)
        if changed:
            note = f"文档未经检查：{_names(documents)}。" if documents else ""
            if view.altered_tests:
                note += f"改动了原有测试（启动时已允许）：{_names(view.altered_tests)}。"
            return _end(view, "succeeded", "checks_passed", "所有必需检查在最终版本上通过。" + note + unseen, ev)
        return _end(view, "succeeded", "answered", "模型已作答，本任务不要求修改文件。" + unseen, ev)

    if view.rejections:
        # W6 / H16: "nobody could approve" is not "the user said no" — an
        # unattended run says which it was.
        unattended = [r for r in view.rejections if r.get("by") == "unattended"]
        by_user = [r for r in view.rejections if r.get("by") == "user"]
        what = "；".join(f"{r.get('tool_name', 'tool')}（{r.get('reason', '')}）" for r in view.rejections)
        if unattended:
            return _end(
                view, "blocked", "approval_unavailable",
                f"需要授权才能继续，但这次运行没有人可以回答：{what}。未获批准的操作没有执行，运行停止。",
                ev, unmet=unmet_items(),
            )
        if by_user:
            return _end(
                view, "blocked", "key_operation_rejected",
                f"用户拒绝了关键操作：{what}。没有可行的替代操作，运行停止。", ev, unmet=unmet_items(),
            )
        return _end(
            view, "blocked", "denied_by_policy",
            f"策略拒绝了关键操作：{what}。运行停止。", ev, unmet=unmet_items(),
        )

    if ev.failing:
        return _judge_failure(view, ev, policy, unmet_items)

    can_continue = view.model_finished and not view.halted and view.nudges_used < policy.max_nudges

    if never_changed:
        if can_continue:
            return CompletionVerdict(
                status="running", finish_reason="continue_make_change",
                reason="任务要求修改代码，但至今没有任何有效变更。",
                unmet=unmet_items(), evidence=ev.summary(),
                # Not an order to change something: with a real model that
                # turned a greeting into a search for anything to edit.
                nudge=(
                    "This task asks for a change to the code, but no file has been changed so "
                    "far. If the user's request needs a change, make it now with write_file / "
                    "edit_file. If it does not — a question, a conversation, an explanation — do "
                    "not invent one and do not answer again: reply with the single line "
                    f"{DECLINE_MARKER} and nothing else. If a change is needed but something "
                    "prevents you, state exactly what instead of reporting completion."
                ),
            )
        return _end(
            view, "failed", "requirement_unmet",
            "要求修改代码，但运行结束时没有任何有效变更。", ev, unmet=unmet_items(),
        )

    if ev.stale:
        return _end(
            view, "unverified", "evidence_stale",
            "文件在最后一次检查之后又被修改，旧证据已失效，需要重验：" + "、".join(ev.stale),
            ev, unmet=unmet_items(),
        )
    if ev.missing:
        return _end(
            view, "unverified", "evidence_missing",
            "缺少检查证据，无法确认改动可用：" + "、".join(ev.missing), ev, unmet=unmet_items(),
        )
    if view.altered_tests and not view.allow_test_changes:
        # The checks passed — but against tests the run rewrote. Whether the
        # old expectation was wrong is for a person to say.
        return _end(
            view, "unverified", "tests_changed",
            f"检查虽然通过，但运行改动了原有的测试，不能用来证明改动正确：{_names(view.altered_tests)}。"
            "请人工复核；确实需要改测试的任务，启动时加 --allow-test-changes，或在会话里先输入 /allow-test-changes on。",
            ev, unmet=unmet_items(),
        )
    if scope_unknown:
        return _end(
            view, "unverified", "unknown_change_scope",
            f"{view.unresolved_changes} 项操作的变更范围未知（Shell 命令，或结果无法核实的中断操作）。",
            ev, unmet=unmet_items(),
        )
    return _end(
        view, "unverified", "no_applicable_check",
        f"有改动没有适用的必需检查，未经验证，请人工复核：{_names(unchecked)}。", ev, unmet=unmet_items(),
    )


def _names(paths: list[str], limit: int = 5) -> str:
    return "、".join(paths[:limit]) + (f" 等 {len(paths)} 个文件" if len(paths) > limit else "")


def _budget_reason(view: RunView, stop: str, tail: str) -> str:
    """Why the run was stopped, in the words of the dimension that ran out."""
    used = view.budget_used or {}

    def pair(dimension: str, unit: str = "") -> str:
        figures = used.get(dimension)
        if not figures:
            return "?/?"
        shown = [f"{float(f):.0f}" if isinstance(f, float) else str(f) for f in figures[:2]]
        return f"{shown[0]}/{shown[1]}{unit}"

    if stop == "tool_calls":
        return f"工具调用预算用完（{pair('tool_calls')} 次），模型请求的其余工具调用没有执行。{tail}"
    if stop == "time":
        return f"运行时间达到上限（{pair('time', ' 秒')}），运行停止。{tail}"
    if stop == "stalled":
        action = f"：{view.stall_action}" if view.stall_action else ""
        return (f"模型连续 {view.stall_repeats} 次重复同一组动作{action}，结果相同，工作区版本没有变化，"
                f"运行停止。{tail}")
    figures = used.get("model_calls")
    shown = f"{figures[0]}/{figures[1]}" if figures else f"{view.loops_used}/{view.max_loops}"
    return f"循环预算用完（{shown} 轮）时模型尚未结束。{tail}"


def failure_split(check: dict) -> tuple[int, int]:
    """(#pre-existing, #new) failing tests of one failed check.  A check that
    failed without naming its tests counts as one new failure."""
    failures, known = check.get("failures") or [], set(check.get("preexisting") or ())
    old = sum(1 for f in failures if f.get("test") in known)
    return old, (len(failures) - old) if failures else 1


def _judge_failure(view: RunView, ev: _Evidence, policy: CompletionPolicy, unmet_items) -> CompletionVerdict:
    """A required check fails on the final version: repair, stop as failed,
    or stop early because the last repair changed nothing."""
    old = sum(failure_split(c)[0] for c in ev.failing)
    new = sum(failure_split(c)[1] for c in ev.failing)
    # What is left at the end is named for what it is: failures the run
    # introduced, or ones that were there before it.
    finish_reason = "preexisting_failures" if old and not new else "checks_failed"
    attribution = (
        f"（其中 {old} 项失败在运行前就已存在，不是本次修改引入的）" if old and new
        else "（这些失败在运行前就已存在，不是本次修改引入的）" if old
        else ""
    )

    key = repair_key(view, ev.failing)
    if view.repair_key and key == view.repair_key:
        # The model was asked to repair exactly this and nothing changed:
        # asking again would be a blind retry.
        return _end(
            view, "failed", finish_reason,
            "必需检查再次失败，且上次提醒后工作区没有变化（同一错误、没有进展），停止重试："
            + _failed_names(ev.failing) + attribution,
            ev, unmet=unmet_items(),
        )
    if view.repair_rounds > policy.max_repair_rounds:
        return _end(
            view, "failed", finish_reason,
            f"必需检查连续 {view.repair_rounds} 轮未通过，超过修复上限（{policy.max_repair_rounds}）："
            + _failed_names(ev.failing) + attribution,
            ev, unmet=unmet_items(),
        )
    if view.model_finished and not view.halted:
        return CompletionVerdict(
            status="running", finish_reason="continue_repair",
            reason="必需检查在最终版本上未通过，再给模型一次修复机会。",
            unmet=unmet_items(), evidence=ev.summary(),
            nudge=_repair_nudge(view, ev.failing, policy),
            repair_key=key,
        )
    return _end(
        view, "failed", finish_reason,
        "必需检查在最终版本上未通过，且已没有剩余的修复机会。", ev, unmet=unmet_items(),
    )


def _end(
    view: RunView,
    status: RunStatus,
    finish_reason: str,
    reason: str,
    ev: _Evidence,
    unmet: list[str] | None = None,
) -> CompletionVerdict:
    return CompletionVerdict(
        status=status, finish_reason=finish_reason, reason=reason,
        unmet=list(unmet or []), evidence=ev.summary(),
    )


def status_line(verdict: CompletionVerdict, changed: int = 0) -> str:
    """One CLI line: the outcome a user needs to see after the final text."""
    parts = [f"[run] {verdict.status}"]
    if changed:
        parts.append(f"{changed} file(s) changed")
    if verdict.unmet:
        parts.append("missing: " + "; ".join(verdict.unmet[:3]))
    return " — ".join(parts) + f" ({verdict.reason})"
