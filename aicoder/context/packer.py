"""Unified context packer — single entry point for LLM message assembly.

All graph nodes and runners that need to build the full LLM message list
must go through ``pack_context()`` instead of manually calling the
individual message_builder helpers.

The underlying message_builder functions are still used for the actual
construction — ContextPacker orchestrates them into a coherent whole.

v1.2: Budget is applied in layered order:
1. tool_trace_tokens — trim old tool output bodies in the history view
2. history_tokens — trim the (possibly condensed) history to budget
3. focused_file_tokens — trim chat file content to budget
4. repo_map_tokens — repo map budget

W4 / H11: every trim says what it cut and why (``PackedContext._layer_trace["trims"]``),
history is dropped in whole pairs and tool rounds, and ``compact_messages``
protects what the run still needs when the input outgrows the window.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

from .policies import ContextBudget, get_context_budget_for_mode, get_context_policy
from .tool_trace_policy import (
    classify_output,
    is_tool_call as _is_call,
    is_tool_result as _is_result,
    output_allowance,
)

if TYPE_CHECKING:
    from ..coders.base_coder import Coder


@dataclass
class PackedContext:
    """Result of context packing — ready for LLM consumption."""

    system_messages: list[dict[str, Any]] = field(default_factory=list)
    conversation_messages: list[dict[str, Any]] = field(default_factory=list)
    # v1.2.3: per-layer trace for context observability
    _layer_trace: dict[str, Any] = field(default_factory=dict)

    @property
    def all_messages(self) -> list[dict[str, Any]]:
        return self.system_messages + self.conversation_messages


def _approx_token_count(messages: list[dict[str, Any]]) -> int:
    """Rough token estimate: ~4 chars per token."""
    total = 0
    for m in messages:
        total += len(m.get("content", "") or "")
    return total // 4


def _trim_to_budget(
    messages: list[dict[str, Any]],
    budget_tokens: int,
    reasons: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Drop the oldest history until within budget — in whole units.

    A user/assistant pair goes together and a tool call goes with all of its
    results; the kept history never starts with a result whose call is gone
    (W4 / H11: a stray ``tool`` message is rejected by the provider).
    ``reasons`` collects what was dropped and why.
    """
    if _approx_token_count(messages) <= budget_tokens:
        return messages

    trimmed = list(messages)
    before = _approx_token_count(trimmed)
    dropped = 0
    while len(trimmed) >= 2 and _approx_token_count(trimmed) > budget_tokens:
        first = trimmed[0]
        if _is_call(first):
            count = 1
            while count < len(trimmed) and _is_result(trimmed[count]):  # a call with all its results
                count += 1
        elif len(trimmed) > 1 and _is_call(trimmed[1]):
            count = 2  # the request and the call that answers it go together
            while count < len(trimmed) and _is_result(trimmed[count]):
                count += 1
        elif len(trimmed) > 1 and first.get("role") == "user" and trimmed[1].get("role") == "assistant":
            count = 2  # a user/assistant pair
        else:
            count = 1
        trimmed = trimmed[count:]
        dropped += count
        while trimmed and _is_result(trimmed[0]):  # never start with a stray result
            trimmed = trimmed[1:]
            dropped += 1
    if reasons is not None and dropped:
        reasons.append({
            "layer": "history", "reason": "history_tokens",
            "detail": f"{dropped} oldest message(s) dropped (whole pairs and tool rounds)",
            "tokens_before": before, "tokens_after": _approx_token_count(trimmed),
        })
    return trimmed


# --- File-section splitting for focused_file_preference strategies ---

_FILE_BOUNDARY_RE = re.compile(r'\n\n(?=---\s)')


def _split_file_sections(content: str) -> tuple[str, list[str]]:
    """Split content into header + file sections by ``--- name ---`` markers."""
    parts = _FILE_BOUNDARY_RE.split(content)
    if len(parts) <= 1:
        return content, []
    header = parts[0]
    sections = [p for p in parts[1:] if p.strip()]
    return header, sections


def _depth_trim_content(content: str, max_chars: int) -> str:
    """Drop entire trailing file sections to fit within *max_chars*."""
    header, sections = _split_file_sections(content)
    if not sections:
        return content[:max_chars]
    result = header
    for section in sections:
        candidate = result + "\n\n" + section
        if len(candidate) > max_chars:
            break
        result = candidate
    return result


def _breadth_trim_content(content: str, max_chars: int) -> str:
    """Keep all file sections but truncate each proportionally."""
    header, sections = _split_file_sections(content)
    if not sections:
        return content[:max_chars]
    margin = len(sections) * 30
    available = max_chars - len(header) - margin
    if available <= 0:
        return content[:max_chars]
    per_section = available // len(sections)
    trimmed = []
    for section in sections:
        if len(section) <= per_section:
            trimmed.append(section)
        else:
            trimmed.append(section[:per_section] + "\n...[file trimmed]")
    return header + "\n\n".join(trimmed)


def _balanced_trim_content(content: str, max_chars: int) -> str:
    """Keep full sections until budget, then truncate the next one."""
    header, sections = _split_file_sections(content)
    if not sections:
        return content[:max_chars]
    result = header
    for section in sections:
        candidate = result + "\n\n" + section
        if len(candidate) > max_chars:
            remaining = max_chars - len(result) - 2
            if remaining > 50:
                result = result + "\n\n" + section[:remaining] + "\n...[file trimmed]"
            break
        result = candidate
    return result


def _trim_focused_files(
    messages: list[dict[str, Any]],
    budget_tokens: int,
    mode: str = "act",
) -> list[dict[str, Any]]:
    """Trim chat file messages to fit within focused_file_tokens budget.

    Strategy:
    1. Calculate total tokens of all chat file messages
    2. If over budget, find the file-content user message and truncate it
    3. Preserve first-message/workspace pairs (they are small)

    In act mode the budget is larger (8000) so more focused content survives.
    In sniff mode the budget is smaller (4000) so aggressive trimming happens.
    """
    if not messages or budget_tokens <= 0:
        return messages

    total_tokens = _approx_token_count(messages)
    if total_tokens <= budget_tokens:
        return messages

    result = list(messages)

    # Find the file-content user message (contains "Files added to chat")
    file_msg_idx = None
    for i, m in enumerate(result):
        content = m.get("content", "") or ""
        if m.get("role") == "user" and "Files added to chat" in content:
            file_msg_idx = i
            break

    # Fallback: trim the largest user message
    if file_msg_idx is None:
        user_indices = [
            (i, len(m.get("content", "") or ""))
            for i, m in enumerate(result) if m.get("role") == "user"
        ]
        if user_indices:
            file_msg_idx = max(user_indices, key=lambda x: x[1])[0]

    if file_msg_idx is None:
        return result

    # Budget remaining for the file-content message after reserving space for others
    other_chars = sum(
        len(m.get("content", "") or "")
        for i, m in enumerate(result) if i != file_msg_idx
    )
    file_budget_tokens = budget_tokens - (other_chars // 4)
    max_file_chars = max(file_budget_tokens, 0) * 4

    content = result[file_msg_idx].get("content", "") or ""

    if max_file_chars <= 0:
        # No room — keep only the header line
        header_end = content.find("\n\n")
        result[file_msg_idx] = dict(result[file_msg_idx])
        if header_end > 0:
            result[file_msg_idx]["content"] = content[:header_end] + "\n\n[trimmed: focused_file_tokens budget exhausted]"
        else:
            result[file_msg_idx]["content"] = "[trimmed: focused_file_tokens budget exhausted]"
        result[file_msg_idx]["_focused_trimmed"] = True
        return result

    if len(content) > max_file_chars:
        result[file_msg_idx] = dict(result[file_msg_idx])
        pref = get_context_policy(mode).focused_file_preference
        if pref == "breadth":
            trimmed = _breadth_trim_content(content, max_file_chars)
        elif pref == "depth":
            trimmed = _depth_trim_content(content, max_file_chars)
        else:  # balanced
            trimmed = _balanced_trim_content(content, max_file_chars)
        result[file_msg_idx]["content"] = trimmed + "\n...[trimmed to focused_file_tokens budget]"
        result[file_msg_idx]["_focused_trimmed"] = True

    return result


def _trim_tool_traces(
    messages: list[dict[str, Any]],
    budget_tokens: int,
    reasons: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Trim old tool output bodies to fit within tool_trace_tokens.

    Detects tool trace messages across roles:
    - user: "[tool_name] Result:..." / "[tool_name] FAILED:..." (CoT path)
    - assistant: "[tool_name] Result:..." (CoT assistant observations)
    - tool: structured FC tool messages

    Only older half of traces are trimmed — recent traces stay intact.
    ``reasons`` (W4 / H11) collects what was done and why.
    """
    if not messages or budget_tokens <= 0:
        return messages

    # Identify tool trace messages across all roles
    tool_trace_indices = []
    for i, m in enumerate(messages):
        role = m.get("role", "")
        content = m.get("content") or ""
        # FC tool messages
        if role == "tool":
            tool_trace_indices.append(i)
        # CoT text-form observations: "[tool_name] ..."
        elif content and content.startswith("[") and "]" in content:
            tool_trace_indices.append(i)

    if not tool_trace_indices:
        return messages

    # Calculate total trace tokens
    total_trace = sum(
        len(messages[i].get("content", "")) // 4
        for i in tool_trace_indices
    )
    if total_trace <= budget_tokens:
        return messages

    # Trim from oldest trace messages, keeping recent ones intact
    result = list(messages)
    target_per_trace = budget_tokens // max(len(tool_trace_indices), 1)
    max_trace_content = target_per_trace * 4  # chars

    # Only trim the older half of traces — recent traces stay full
    split = len(tool_trace_indices) // 2
    shortened = 0
    for idx_pos in range(split):
        i = tool_trace_indices[idx_pos]
        content = result[i].get("content", "")
        if len(content) > max_trace_content:
            result[i] = dict(result[i])
            result[i]["content"] = content[:max_trace_content] + "\n...[trimmed]"
            result[i]["_trace_trimmed"] = True
            shortened += 1
    if reasons is not None and shortened:
        reasons.append({
            "layer": "tool_trace", "reason": "tool_trace_tokens",
            "detail": f"{shortened} old tool outputs shortened (older half only)",
            "tokens_before": total_trace,
            "tokens_after": sum(len(result[i].get("content", "")) // 4 for i in tool_trace_indices),
        })
    return result


# ---------------------------------------------------------------------------
# W4 / H11 — protected compaction
# ---------------------------------------------------------------------------

#: How many of the latest non-result user messages (reminders, recovery
#: hints, the judge's unmet conditions) can never be dropped.
_PROTECTED_INSTRUCTIONS = 3
#: Upper bound on the per-item entries of a report: the record of a long
#: output must not become the next long output.
_MAX_REPORT_ACTIONS = 200


@dataclass
class CompactionReport:
    """What one compaction did — the occupancy of every part of the input
    and, item by item, what was shortened or dropped and why."""

    budget_tokens: int = 0
    tool_output_budget: int = 0
    before_tokens: int = 0
    after_tokens: int = 0
    tool_output_tokens_after: int = 0
    #: tokens each part takes AFTER compaction: norms, goal, instructions,
    #: failures, latest_results, tool_output, other
    sections: dict[str, int] = field(default_factory=dict)
    #: whether the parts the next repair needs are still there (None: the
    #: input never had one): goal, norms, instructions, last_failure
    kept: dict[str, bool | None] = field(default_factory=dict)
    #: ``{"index", "kind": "truncate" | "drop", "reason", "before", "after"}``
    actions: list[dict[str, Any]] = field(default_factory=list)
    truncated: int = 0
    dropped_rounds: int = 0
    #: the protected part alone is larger than the budget: the input goes
    #: out over the budget rather than losing the goal or the rules
    over_budget: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_tokens": self.budget_tokens,
            "tool_output_budget": self.tool_output_budget,
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "tool_output_tokens_after": self.tool_output_tokens_after,
            "sections": dict(self.sections),
            "kept": dict(self.kept),
            "actions": [dict(a) for a in self.actions[:_MAX_REPORT_ACTIONS]],
            "truncated": self.truncated,
            "dropped_rounds": self.dropped_rounds,
            "over_budget": self.over_budget,
        }


def is_tool_call(message: dict) -> bool:
    """An assistant message that asks for tool calls (either runner writes
    ``tool_calls`` on it)."""
    return _is_call(message)


def is_tool_result(message: dict) -> bool:
    """A tool result as either runner writes it (see tool_trace_policy)."""
    return _is_result(message)


def _is_failure(message: dict) -> bool:
    content = message.get("content") or ""
    head = content.split("\n", 1)[0]
    if message.get("role") == "tool":
        return content.startswith("FAILED:") or content.startswith("User rejected the tool call.")
    return "FAILED:" in head or "REJECTED by user" in head


def _message_tokens(token_fn, message: dict) -> int:
    try:
        return int(token_fn([message]))
    except Exception:
        return len(str(message.get("content") or "")) // 4


def _truncate_marker(kept: int, total: int, reason: str) -> str:
    return (f"\n...[output truncated: {kept} of {total} chars kept — {reason}; "
            "to see the rest, read it again]...\n")


def _shorten(content: str, allowance_tokens: int, reason: str) -> str:
    """Head + tail of a long output.  The head keeps the label a reader (and
    the parser of a CoT observation) needs; the tail often holds the error."""
    total_chars = len(content)
    if allowance_tokens <= 0:
        return _truncate_marker(0, total_chars, reason)
    budget_chars = max(60, allowance_tokens * 4 - 80)
    head_chars = int(budget_chars * 0.75)
    tail_chars = budget_chars - head_chars
    if head_chars + tail_chars >= total_chars:
        return content
    head, tail = content[:head_chars], (content[-tail_chars:] if tail_chars else "")
    return head + _truncate_marker(len(head) + len(tail), total_chars, reason) + tail


def _rounds(messages: list[dict]) -> list[list[int]]:
    """``[call index, result index, ...]`` for every tool call, in order."""
    rounds: list[list[int]] = []
    i = 0
    while i < len(messages):
        if is_tool_call(messages[i]):
            group = [i]
            i += 1
            while i < len(messages) and is_tool_result(messages[i]):
                group.append(i)
                i += 1
            rounds.append(group)
        else:
            i += 1
    return rounds


def _classify(messages: list[dict], goal: str | None, rounds: list[list[int]]) -> list[str]:
    """A class per message: what it may cost and what it may lose."""
    classes: list[str] = []
    goal_index = None
    if goal is not None:
        goal_index = next((i for i, m in enumerate(messages)
                           if m.get("role") == "user" and (m.get("content") or "") == goal), None)
    instructions = [i for i, m in enumerate(messages)
                    if m.get("role") == "user" and not is_tool_result(m)]
    protected_instructions = set(instructions[-_PROTECTED_INSTRUCTIONS:])
    last_failure = None
    for group in rounds:
        for i in group[1:]:
            if _is_failure(messages[i]):
                last_failure = i
    failure_round = next((g for g in rounds if last_failure in g), []) if last_failure is not None else []
    latest_round = rounds[-1] if rounds else []
    for i, m in enumerate(messages):
        if m.get("role") == "system":
            classes.append("norms")
        elif i == goal_index:
            classes.append("goal")
        elif i in protected_instructions:
            classes.append("instruction")
        elif i in failure_round:
            classes.append("failure")
        elif i in latest_round:
            classes.append("latest")
        elif is_tool_call(m):
            classes.append("call")
        elif is_tool_result(m):
            classes.append("tool_output")
        else:
            classes.append("other")
    return classes


_OUTPUT_CLASSES = ("tool_output", "latest", "failure")
_NEVER_DROPPED = ("norms", "goal", "instruction", "failure", "latest")


def compact_messages(
    messages: list[dict[str, Any]],
    *,
    budget_tokens: int,
    token_fn,
    tool_output_tokens: int | None = None,
    goal: str | None = None,
    relevance=None,
) -> tuple[list[dict[str, Any]], CompactionReport]:
    """Bring the effective input within its budgets without losing what the
    next step needs (W4 / H11).

    Two budgets: the whole input (``budget_tokens``: the model's window minus
    the reserve) and the tool results in it (``tool_output_tokens``: see
    ``policies.tool_output_budget``).

    What can never be dropped: the system messages (the rules), the task
    goal, the latest few user instructions (reminders, unmet conditions) and
    the latest failure with its call.  The latest round's results are kept
    whole unless they alone overflow the window.

    What gives way, in order: old tool outputs are shortened, and shortened
    again to a stub if that is not enough — least
    relevant first (``relevance(result, call)`` in 0..1 says which are about
    key files; recency counts too) — then the oldest tool rounds are dropped
    call and results together, then old plain history.  A call is never
    separated from its results.

    Returns the compacted list and the report of what was done and why.
    """
    report = CompactionReport(budget_tokens=budget_tokens,
                              tool_output_budget=tool_output_tokens or 0)
    if not messages:
        return list(messages), report
    sizes = [_message_tokens(token_fn, m) for m in messages]
    rounds = _rounds(messages)
    classes = _classify(messages, goal, rounds)
    work = list(messages)
    present = [True] * len(messages)
    shortened: set[int] = set()

    def total() -> int:
        return sum(s for s, p in zip(sizes, present) if p)

    def output_total() -> int:
        return sum(s for s, p, c in zip(sizes, present, classes) if p and c in _OUTPUT_CLASSES)

    try:
        report.before_tokens = int(token_fn(messages))
    except Exception:
        report.before_tokens = total()

    def round_of(index: int) -> list[int]:
        return next((g for g in rounds if index in g), [index])

    def truncate(index: int, reason: str, max_tokens: int | None = None, tight: bool = False) -> None:
        call = round_of(index)[0]
        tier = classify_output(
            is_failure=classes[index] == "failure",
            is_latest=classes[index] == "latest",
            age_rank=sum(1 for g in rounds if g[0] > call),
            relevance=float(relevance(work[index], work[call])) if relevance else 0.0,
        )
        allowance = output_allowance(tier.tier, tight)
        if allowance is None and max_tokens is None:
            return  # must keep whole
        allowance_tokens = (allowance // 4) if allowance is not None else None
        if max_tokens is not None:
            allowance_tokens = max_tokens if allowance_tokens is None else min(allowance_tokens, max_tokens)
        label = reason if tier.reason in reason else f"{reason}: {tier.reason}"
        before = sizes[index]
        content = work[index].get("content") or ""
        # from the original, so that a second cut does not cut the first one's marker
        new_content = _shorten(messages[index].get("content") or "", allowance_tokens or 0, label)
        if len(new_content) >= len(content):
            return
        work[index] = {**work[index], "content": new_content}
        sizes[index] = _message_tokens(token_fn, work[index])
        report.truncated += index not in shortened
        shortened.add(index)
        report.actions.append({
            "index": index, "kind": "truncate", "reason": label,
            "before": before, "after": sizes[index],
        })

    def order(indices: list[int]) -> list[int]:
        """Least relevant first, oldest first among equals."""
        def key(i: int) -> tuple:
            call = round_of(i)[0]
            rel = float(relevance(work[i], work[call])) if relevance else 0.0
            return (rel, i)
        return sorted(indices, key=key)

    # 1. the tool results alone: over their own budget -> shorten old outputs
    if tool_output_tokens is not None and output_total() > tool_output_tokens:
        candidates = order([i for i, c in enumerate(classes) if c == "tool_output"])
        for tight in (False, True):
            for i in candidates:
                if output_total() <= tool_output_tokens:
                    break
                truncate(i, "tool_trace_budget", tight=tight)

    # 2. the whole input: over the window
    if total() > budget_tokens:
        candidates = order([i for i, c in enumerate(classes) if c == "tool_output"])
        for tight in (False, True):
            for i in candidates:
                if total() <= budget_tokens:
                    break
                truncate(i, "context_window", tight=tight)
        # oldest rounds, call and results together
        for group in rounds:
            if total() <= budget_tokens:
                break
            if any(classes[i] in _NEVER_DROPPED for i in group):
                continue
            lost = sum(sizes[i] for i in group)
            for i in group:
                present[i] = False
            report.dropped_rounds += 1
            report.actions.append({
                "index": group[0], "kind": "drop", "reason": "context_window: oldest tool round (call and results)",
                "before": lost, "after": 0, "messages": len(group),
            })
        # old plain history, oldest first, in user/assistant pairs
        i = 0
        while i < len(messages) and total() > budget_tokens:
            if classes[i] != "other" or not present[i]:
                i += 1
                continue
            lost = sizes[i]
            present[i] = False
            count = 1
            if (i + 1 < len(messages) and classes[i + 1] == "other" and present[i + 1]
                    and messages[i].get("role") == "user" and messages[i + 1].get("role") == "assistant"):
                present[i + 1] = False
                lost += sizes[i + 1]
                count = 2
            report.actions.append({
                "index": i, "kind": "drop", "reason": "context_window: oldest history",
                "before": lost, "after": 0, "messages": count,
            })
            i += count
        # last resort: the latest round's successes (never the latest
        # failure) — and only as far as the window demands: everything else
        # stays, so the latest result keeps all the room that is left
        if total() > budget_tokens and rounds:
            for i in reversed(rounds[-1][1:]):
                if total() <= budget_tokens:
                    break
                if classes[i] == "latest" and present[i] and i not in shortened:
                    others = total() - sizes[i]
                    truncate(i, "context_window: latest result", max_tokens=int((budget_tokens - others) * 0.95))
            # the protected part alone is too large: it goes out as it is
            report.over_budget = total() > budget_tokens

    kept = [m for m, p in zip(work, present) if p]
    try:
        report.after_tokens = int(token_fn(kept))
    except Exception:
        report.after_tokens = total()
    report.tool_output_tokens_after = output_total()
    kept_classes = [c for c, p in zip(classes, present) if p]
    report.sections = {name: 0 for name in ("norms", "goal", "instructions", "failures", "latest_results",
                                              "tool_output", "other")}
    for s, p, c in zip(sizes, present, classes):
        if p:
            key = {"instruction": "instructions", "failure": "failures", "latest": "latest_results",
                   "call": "tool_output"}.get(c, c)
            report.sections[key] += s
    for name, cls in (("goal", "goal"), ("norms", "norms"), ("instructions", "instruction"),
                      ("last_failure", "failure")):
        had = any(c == cls for c in classes)
        report.kept[name] = (cls in kept_classes) if had else None
    return kept, report


def pack_context(
    coder: "Coder",
    user_input: str,
    mode: str,
    runner_type: str,
    history_override: list[dict[str, Any]] | None = None,
) -> PackedContext:
    """Build the full LLM context from coder state.

    Centralizes:
    1. System prompt construction
    2. Runtime state attachment
    3. Mode-specific attachments
    4. History messages (from history view, trimmed by budget)
    5. Tool trace trimming (tool_trace_tokens)
    6. File context (chat files) — focused_file_tokens budget
    7. Current messages
    8. User input
    9. Repo context

    Args:
        coder: The Coder instance with all state.
        user_input: The user's latest input.
        mode: Current execution mode ("sniff", "plan", "act").
        runner_type: "function-calling" or "cot".
        history_override: When provided (e.g. by FC runner's
            ``build_history_messages()``), used in place of
            ``coder.done_messages`` so that structured tool_calls /
            tool messages survive into the final LLM context.

    Returns:
        PackedContext with system_messages and conversation_messages.
    """
    from ..coders.message_builder import (
        build_system_messages,
        build_runtime_state_messages,
        build_mode_messages,
        build_chat_files_messages,
    )

    budget = get_context_budget_for_mode(mode)
    policy = get_context_policy(mode)

    # --- System section ---
    # Order matters for provider prompt caching: stable content first
    # (base prompt, project instructions), volatile content last
    # (runtime state, mode attachments).
    system_messages: list[dict[str, Any]] = []
    system_messages.extend(build_system_messages(coder))
    from .project_instructions import load_project_instructions
    system_messages.extend(load_project_instructions(coder.root))
    system_messages.extend(build_runtime_state_messages(coder))
    system_messages.extend(build_mode_messages(coder))

    # Structured plan state: volatile (changes as steps complete) — after
    # the stable prefix, with runtime state. Keeps the model oriented in
    # long multi-step turns and survives condensation of older messages.
    plan_steps = getattr(coder, "plan_state", None)
    if plan_steps:
        from ..plan import render_checklist
        system_messages.append({
            "role": "system",
            "content": "Current plan (maintain via the update_plan tool):\n"
                       + render_checklist(list(plan_steps)),
        })

    # --- Conversation section ---
    conversation_messages: list[dict[str, Any]] = []
    trace: dict[str, int] = {}

    # History: prefer structured rebuild from runner (FC), fall back to done_messages (CoT)
    if history_override is not None:
        # Compat fallback: explicit override takes precedence
        history = list(history_override)
    else:
        # v1.2: use history view to get the right history for this runner type
        from .history_view import build_llm_history_view
        history = build_llm_history_view(coder, mode, runner_type)

    # v1.2: apply tool_trace_tokens trimming before history budget trim
    trims: list[dict[str, Any]] = []  # W4 / H11: what was cut, and why
    history = _trim_tool_traces(history, budget.tool_trace_tokens, trims)

    # v1.2: history_tokens now applies to the (possibly condensed) history view
    history = _trim_to_budget(history, budget.history_tokens, trims)
    trace["history_start"] = len(conversation_messages)
    conversation_messages.extend(history)
    trace["history_end"] = len(conversation_messages)

    # File context (chat files, workspace info) — enforce focused_file_tokens
    trace["chat_files_start"] = len(conversation_messages)
    chat_files_raw = build_chat_files_messages(coder)
    trace["focused_file_tokens_before"] = _approx_token_count(chat_files_raw)
    chat_files = _trim_focused_files(chat_files_raw, budget.focused_file_tokens, mode)
    trace["focused_file_tokens_after"] = _approx_token_count(chat_files)
    if trace["focused_file_tokens_after"] < trace["focused_file_tokens_before"]:
        trims.append({
            "layer": "focused_files", "reason": "focused_file_tokens",
            "detail": f"{policy.focused_file_preference}: file sections shortened",
            "tokens_before": trace["focused_file_tokens_before"],
            "tokens_after": trace["focused_file_tokens_after"],
        })
    conversation_messages.extend(chat_files)
    trace["chat_files_end"] = len(conversation_messages)

    # Current in-progress messages
    trace["current_start"] = len(conversation_messages)
    conversation_messages.extend(coder.cur_messages)
    trace["current_end"] = len(conversation_messages)

    # User input (new message)
    trace["user_input_start"] = len(conversation_messages)
    if user_input:
        conversation_messages.append(dict(role="user", content=user_input))
    trace["user_input_end"] = len(conversation_messages)

    # Repo context slot
    repo_ctx = build_repo_context(coder, mode, budget.repo_map_tokens)
    trace["repo_count"] = len(repo_ctx)
    trace["repo_budget_tokens"] = budget.repo_map_tokens
    trace["repo_token_estimate"] = _approx_token_count(repo_ctx)
    if repo_ctx:
        # Insert repo context after system, before conversation
        conversation_messages = repo_ctx + conversation_messages
        # Adjust trace offsets for prepended repo context
        offset = len(repo_ctx)
        for key in ("history_start", "history_end", "chat_files_start",
                     "chat_files_end", "current_start", "current_end",
                     "user_input_start", "user_input_end"):
            if key in trace:
                trace[key] += offset
        trace["repo_start"] = 0
        trace["repo_end"] = offset

    # v1.3: policy observability in trace
    trace["policy_detail_level"] = policy.repo_detail_level
    trace["policy_include_symbols"] = policy.include_symbols
    trace["policy_include_snippets"] = policy.include_snippets
    trace["policy_focused_pref"] = policy.focused_file_preference
    trace["trims"] = trims

    return PackedContext(
        system_messages=system_messages,
        conversation_messages=conversation_messages,
        _layer_trace=trace,
    )


def build_repo_context(
    coder: "Coder",
    mode: str,
    budget_tokens: int,
) -> list[dict[str, Any]]:
    """Build repo context messages within the given budget.

    Delegates to ``aicoder.context.repo_map.build_repo_context()``.
    """
    from .repo_map import build_repo_context as _build_repo_context
    return _build_repo_context(coder, mode, budget_tokens)


def federation_context_messages(bundle: Any) -> list[dict[str, Any]]:
    """Convert a RestoreBundle into LLM-consumable messages.

    Returns a list of user/assistant message pairs describing the federated
    context from prior sessions. Empty list if bundle has no content.
    """
    if bundle is None:
        return []

    sections: list[str] = []

    if getattr(bundle, "goals", None):
        goals_text = "\n".join(f"  - {g}" for g in bundle.goals)
        sections.append(f"Prior session goals:\n{goals_text}")

    if getattr(bundle, "decisions", None):
        dec_text = "\n".join(f"  - {d}" for d in bundle.decisions[:10])
        sections.append(f"Key decisions from prior sessions:\n{dec_text}")

    if getattr(bundle, "open_loops", None):
        loops_text = "\n".join(f"  - {l}" for l in bundle.open_loops[:5])
        sections.append(f"Open items to continue:\n{loops_text}")

    if getattr(bundle, "critical_files", None):
        files_text = ", ".join(bundle.critical_files[:15])
        sections.append(f"Critical files from prior sessions: {files_text}")

    if getattr(bundle, "constraints", None):
        con_text = "\n".join(f"  - {c}" for c in bundle.constraints[:5])
        sections.append(f"Constraints from prior sessions:\n{con_text}")

    if not sections:
        return []

    content = "\n\n".join(sections)
    return [dict(role="user", content=f"[Federation Context]\n{content}")]


def trim_federation_context(bundle: Any, max_tokens: int) -> str:
    """Trim a RestoreBundle's text representation to fit within max_tokens.

    Applies layered trimming: drops oldest goals/decisions first, then
    truncates remaining content to fit the budget.
    """
    if bundle is None:
        return ""

    msgs = federation_context_messages(bundle)
    if not msgs:
        return ""

    combined = "\n".join(m.get("content", "") for m in msgs)
    total_chars = len(combined)
    budget_chars = max_tokens * 4

    if total_chars <= budget_chars:
        return combined

    # Progressive trimming: drop items from the bundle
    import copy
    trimmed = copy.deepcopy(bundle)

    # Phase 1: Truncate decisions (most voluminous)
    if len(trimmed.decisions) > 5:
        trimmed.decisions = trimmed.decisions[-5:]

    # Phase 2: Truncate goals
    if len(trimmed.goals) > 3:
        trimmed.goals = trimmed.goals[-3:]

    # Phase 3: Truncate open loops
    if len(trimmed.open_loops) > 3:
        trimmed.open_loops = trimmed.open_loops[-3:]

    # Phase 4: Truncate critical files
    if len(trimmed.critical_files) > 10:
        trimmed.critical_files = trimmed.critical_files[-10:]

    msgs2 = federation_context_messages(trimmed)
    combined2 = "\n".join(m.get("content", "") for m in msgs2)

    if len(combined2) <= budget_chars:
        return combined2

    # Final fallback: hard truncate
    return combined2[:budget_chars]
