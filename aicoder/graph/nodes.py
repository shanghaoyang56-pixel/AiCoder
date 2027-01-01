"""LangGraph nodes for the aiCoder agent workflow.

Each node receives the full AgentGraphState and returns a dict of state updates.
Nodes access Coder infrastructure via state['_coder'].
"""
from __future__ import annotations

import os
import time
from typing import Any

from ..coders.touched_files import TouchedFiles
from ..context.packer import _message_tokens, compact_messages, is_tool_result
from ..context.policies import tool_output_budget
from ..context.working_set import WorkingSet, call_relevance
from ..exceptions import LLMError, RunCancelled, is_retryable_llm_error
from ..harness.budget import stall_action, stall_fingerprint
from ..harness.completion import (
    BUDGET_DIMENSIONS,
    CompletionPolicy,
    CompletionVerdict,
    RunView,
    check_applies,
    ends_with_decline,
    evaluate_completion,
    preexisting_only,
    status_line,
    without_decline_marker,
)
from ..harness.result import TERMINAL_STATUSES, RunResult, Usage
from ..observability.usage import format_usage
from ..recovery.journal import UNATTENDED, journal_for, params_digest
from ..tools.result import FileEffect, file_digest, relative_path
from ..verification.existing_tests import KEPT_TESTS, altered_tests, take_snapshot
from ..verification.project import TEST_CHECKS
from .state import AgentGraphState, coder_run_key, run_key


def _get_coder(state: AgentGraphState):
    from .state import get_registered_coder
    coder = get_registered_coder(run_key(state))
    if coder:
        return coder
    # Fallback for legacy state that still has _coder
    return state.get("_coder")


def _raise_if_cancelled(coder) -> None:
    """Stop the run at the next safe point once the user cancelled.

    Checked before a model call, before each tool execution and before
    verification — never in the middle of a write.
    """
    io = getattr(coder, "io", None)
    if io is not None and getattr(io, "cancel_requested", False) is True:
        raise RunCancelled("cancelled by the user")


def _run_tasks(coder, tasks, **kwargs):
    """Run checks that end with the run: a cancel stops the one at work
    (a test suite can take minutes) and starts no other."""
    from ..process_tree import CommandCancelled
    from ..verification.runner import run_verification_tasks

    io = getattr(coder, "io", None) if coder is not None else None
    try:
        return run_verification_tasks(
            tasks, should_stop=lambda: getattr(io, "cancel_requested", False) is True, **kwargs)
    except CommandCancelled as err:
        raise RunCancelled(str(err)) from None


# ---------------------------------------------------------------------------
# Budget (W4 / H10) — the run's tracker, reached through the run registry
# ---------------------------------------------------------------------------


def _budget(state: AgentGraphState):
    """The run's budget tracker, or None when the graph is driven without a
    run (tests that build state by hand)."""
    try:
        from ..runners import get_run
        run = get_run(run_key(state))
    except Exception:
        return None
    return getattr(run, "budget", None) if run is not None else None


def _report_compaction(coder, report, state: dict | None) -> None:
    """Put a compaction on the record — and in front of the user."""
    try:
        if state is not None:
            _budget_emit(state)("compaction_applied", report.to_dict(), state.get("loop_count", 0))
        note = getattr(coder, "io", None) and getattr(coder.io, "tool_output", None)
        if note is not None:
            note(f"context compacted: {report.before_tokens} → {report.after_tokens} tokens "
                 f"({report.truncated} tool output(s) shortened, {report.dropped_rounds} round(s) dropped)")
    except Exception:
        pass  # reporting must never break the run


def _budget_emit(state: AgentGraphState):
    """``emit(kind, payload, iteration)`` into the run's event store, or a no-op."""
    store = _get_event_store(state)

    def emit(kind: str, payload: dict, iteration: int = 0) -> None:
        if store is not None:
            store.append(iteration=iteration, kind=kind, payload=payload)

    return emit


def _budget_used(tracker) -> dict:
    """``{dimension: [used, limit]}`` — what the stop reason quotes."""
    if tracker is None:
        return {}
    snap = tracker.snapshot()
    used, limits = snap["used"], snap["limits"]
    return {
        "model_calls": [used["model_calls"], limits["max_model_calls"]],
        "tool_calls": [used["tool_calls"], limits["max_tool_calls"]],
        "time": [used["seconds"], limits["max_seconds"]],
        "repairs": [used["repairs"], limits["max_repairs"]],
    }


def _not_executed(tc: dict, reason: str, error_type: str) -> dict[str, Any]:
    """The result of a call the budget refused: not run, and said so."""
    return {
        "tool_name": tc["name"],
        "params": tc.get("params", {}),
        "success": False,
        "output": "",
        "error": reason,
        "rejected": False,
        "error_type": error_type,
        "summary": f"{tc['name']} was not executed",
        "recommended_next": "Finish with a final answer that says what is still open.",
        "files": [],
        "effects": [],
        "tool_call_id": tc.get("tool_call_id", ""),
    }


def _stall_notice(repeats: int, limit: int, action: str) -> dict[str, Any]:
    """A round that repeated the previous one: tell the model before it costs
    the run."""
    return {
        "tool_name": "stall_warning",
        "success": True,
        "output": (
            f"You just repeated the previous action ({action}) and got exactly the same result; "
            f"nothing in the workspace changed ({repeats} times in a row). Repeating it "
            f"{limit - repeats + 1} more time(s) stops the run. Take a different approach, "
            "or finish with a final answer that says what is still open."
        ),
        "error": "",
        "rejected": False,
        "params": {},
        "summary": f"no progress: the same action {repeats} times in a row",
        "recommended_next": "Change the approach or finish.",
        "files": [],
        "effects": [],
    }


def _trim_messages(coder, messages: list[dict], reserve: int = 4096, state: dict | None = None) -> list[dict]:
    """Bring the input within the model's window without losing what the run
    still needs.

    0. Protected compaction (W4 / H11) — deterministic, no model call: old
       tool outputs are shortened and old tool rounds dropped, while the
       rules, the task goal, the latest instructions, the latest failure and
       the latest result stay.  Every cut is reported
       (``compaction_applied``).
    1. LLM summarization of older messages (if a summarizer is available)
    2. ContextManager truncation (progressive pair dropping)
    3. Emergency truncation (keep system prefix + last N messages)

    Tier 0 handles every case short of a protected part that is alone larger
    than the window; the other tiers remain for that one.
    """
    max_tokens = getattr(coder.main_model, "max_input_tokens", 0)
    if max_tokens <= 0:
        return messages
    token_fn = getattr(coder.main_model, "token_count", None)
    if token_fn is None:
        return messages
    try:
        within_window = token_fn(messages) <= max_tokens - reserve
    except Exception:
        return messages

    mode = getattr(getattr(coder, "tool_exec_state", None), "mode", None) or "act"
    try:
        tool_budget = tool_output_budget(mode, max_tokens)
        results = [m for m in messages if is_tool_result(m)]
        within_tool_budget = not results or sum(
            _message_tokens(token_fn, m) for m in results
        ) <= tool_budget
    except Exception:
        return messages
    if within_window and within_tool_budget:
        return messages

    working_set = getattr(coder, "working_set", None)
    if not isinstance(working_set, WorkingSet):
        working_set = None
    compacted, report = compact_messages(
        messages, budget_tokens=max(1, max_tokens - reserve), token_fn=token_fn,
        tool_output_tokens=tool_budget, goal=(state or {}).get("user_input"),
        relevance=call_relevance(working_set),
    )
    if report.actions:
        _report_compaction(coder, report, state)
        if report.after_tokens <= max_tokens - reserve:
            return compacted
        messages = compacted
    elif report.after_tokens <= max_tokens - reserve:
        return messages

    # Tier 1: LLM summarization (if summarizer is available on the coder)
    summarizer = getattr(coder, "summarizer", None)
    if summarizer is None:
        try:
            from ..history import ChatSummary
            summarizer = ChatSummary(models=[coder.main_model], max_tokens=reserve)
            coder.summarizer = summarizer
        except Exception:
            pass
    if summarizer:
        try:
            if summarizer.too_big(messages):
                summarized = summarizer.summarize(messages)
                if token_fn(summarized) <= max_tokens - reserve:
                    return summarized
        except Exception:
            pass

    # Tier 2: ContextManager truncation (progressive pair dropping)
    try:
        from ..context_manager import ContextManager
        ctx_mgr = ContextManager(
            token_counter=token_fn,
            max_input_tokens=max_tokens,
        )
        snap = ctx_mgr.prepare_messages(messages)
        if snap.truncated and token_fn(snap.messages) <= max_tokens - reserve:
            return snap.messages
    except Exception:
        pass

    # Tier 3: Emergency truncation — drop oldest pairs
    system_end = 0
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            system_end = i
            break

    trimmed = list(messages)
    while len(trimmed) > system_end + 4 and token_fn(trimmed) > max_tokens - reserve:
        if system_end + 2 <= len(trimmed):
            trimmed = trimmed[:system_end] + trimmed[system_end + 2:]
        else:
            break

    if token_fn(trimmed) > max_tokens - reserve:
        trimmed = list(messages[:system_end]) + list(messages[-8:])

    return trimmed


# ---------------------------------------------------------------------------
# Shared: call LLM with retry, return raw text + stream to IO
# ---------------------------------------------------------------------------

def _call_llm(coder, messages: list[dict]) -> str:
    """Call the LLM (stream or non-stream) with 3-retry, return full text."""
    io = coder.io
    text = ""
    for attempt in range(3):
        try:
            if coder.stream:
                resp = coder.main_model.send_completion(messages, stream=True)
                chunks: list[str] = []
                for chunk in resp:
                    if chunk.choices and chunk.choices[0].delta:
                        c = chunk.choices[0].delta.content
                        if c:
                            chunks.append(c)
                            io.print_streaming(c)
                text = "".join(chunks)
            else:
                text = coder.main_model.simple_send(messages) or ""
                if text:
                    io.print_assistant_output(text)
            break
        except Exception as err:
            if attempt < 2 and is_retryable_llm_error(err):
                delay = 2 ** attempt
                io.tool_warning(
                    f"LLM error [{coder.main_model.name}] "
                    f"(retry {attempt + 1}/3 in {delay}s): {err}"
                )
                time.sleep(delay)
            else:
                raise LLMError(coder.main_model.name, str(err))
    return text


def _build_llm_messages(coder) -> list[dict[str, Any]]:
    """Assemble the full message list for the LLM.

    Delegates to pack_context(), which internally uses build_llm_history_view()
    to obtain the correct history for the current runner type (FC/CoT).
    """
    from ..context.packer import pack_context

    mode = getattr(coder, "tool_exec_state", None)
    mode_name = mode.mode if mode else "act"

    runner_type = "cot"
    try:
        from ..runners import get_runner as _get_runner
        runner = _get_runner(coder_run_key(coder))
        if runner and hasattr(runner, "_runner_type"):
            runner_type = runner._runner_type()
    except Exception:
        pass

    packed = pack_context(
        coder, user_input="", mode=mode_name,
        runner_type=runner_type,
    )
    return packed.all_messages


# ---------------------------------------------------------------------------
# Nodes: plan path
# ---------------------------------------------------------------------------

def prepare_context(state: AgentGraphState) -> dict[str, Any]:
    """Build system messages, file context, and mode attachments."""
    coder = _get_coder(state)
    messages = []
    if coder:
        coder._first_message = True
        messages = _build_llm_messages(coder)

    messages.append(dict(role="user", content=state.get("user_input", "")))
    # W5: a resumed attempt is told what the interrupted one already did
    brief = (state.get("recovery") or {}).get("brief") or ""
    if brief:
        messages.append(dict(role="user", content=brief))

    return {
        "phase": "preparing",
        "messages": messages,
    }


def route_mode(state: AgentGraphState) -> str:
    """Route all modes through the shared model loop.

    v1.1: sniff / plan / act all enter the same model -> parse -> permission
    -> execute -> observe cycle.  Mode-specific behavior is controlled by
    ModeConfig (read-only tools, permissions, completion criteria).

    W5: an attempt that continues an interrupted task (``resume_round``) does
    not start with a model call.  It re-enters the loop at the permission
    step with the operations the task still owes, each under its original
    operation id — done ones are skipped by the guard, authorized ones run
    once, the rest is asked about again.
    """
    return "resume" if state.get("resume_round") else "model"


def plan_node(state: AgentGraphState) -> dict[str, Any]:
    """Call the LLM to generate a plan (read-only, no tool execution)."""
    coder = _get_coder(state)
    if not coder:
        return {"phase": "error", "error": "No coder instance in state"}

    io = coder.io
    has_finalize = hasattr(io, "finalize_streaming")

    io.user_input(state.get("user_input", ""))

    coder._first_message = True
    messages = _build_llm_messages(coder)
    messages.append(dict(role="user", content=state.get("user_input", "")))

    plan_text = _call_llm(coder, messages)

    if has_finalize:
        io.finalize_streaming(plan_text)

    coder.cur_messages.append(dict(role="user", content=state.get("user_input", "")))
    coder.cur_messages.append(dict(role="assistant", content=plan_text))

    return {
        "phase": "planning",
        "current_plan": plan_text,
        "messages": messages + [dict(role="assistant", content=plan_text)],
    }


def request_plan_approval(state: AgentGraphState) -> dict[str, Any]:
    """Finalize the plan and write it into state. End the graph here."""
    coder = _get_coder(state)
    plan = state.get("current_plan", "")

    if coder:
        coder.done_messages.extend(coder.cur_messages)
        coder.cur_messages = []
        coder._save_session()

    return {
        "phase": "done",
        "final_response": plan,
    }


# ---------------------------------------------------------------------------
# Nodes: act path
# ---------------------------------------------------------------------------

def model_node(state: AgentGraphState) -> dict[str, Any]:
    """Call the LLM model, stream the response, and detect tool calls."""
    coder = _get_coder(state)
    if not coder:
        return {"phase": "error", "error": "No coder instance in state"}

    io = coder.io
    has_finalize = hasattr(io, "finalize_streaming")
    iteration = state.get("loop_count", 0)

    # W4 / H10: the cap is checked before the call.  With no model call left,
    # or the time budget spent, the model is not asked at all and the run
    # goes to the judge — which reports it as budget-exhausted.
    budget = _budget(state)
    if budget is not None and not budget.reserve("model_calls", iteration):
        warning = getattr(io, "tool_warning", None)
        if warning is not None:
            warning(f"Budget: {budget.stopped} is used up — the model is not called again.")
        return {"phase": "judging", "pending_tool_calls": [], "budget_stop": budget.stopped}

    # First call: append user_input; subsequent loops: messages already contain tool results
    if iteration == 0:
        io.user_input(state.get("user_input", ""))

    messages = state.get("messages", [])
    if not messages:
        coder._first_message = True
        messages = _build_llm_messages(coder)
        messages.append(dict(role="user", content=state.get("user_input", "")))

    # Trim context if messages are too long for the model
    messages = _trim_messages(coder, messages, state=state)

    # Step boundary, not a reset (W2 / H04): edits, rejections and repeat
    # counts belong to the run and must survive the next model call.
    coder.tool_exec_state.begin_step()
    _raise_if_cancelled(coder)

    # --- Try runner delegation first ---
    from ..runners import get_runner as _get_runner
    runner = _get_runner(run_key(state))

    if runner:
        return _model_node_via_runner(state, coder, messages, runner, has_finalize)

    # --- Fallback: original logic when no runner is registered ---
    return _model_node_fallback(state, coder, messages, has_finalize)


#: Sent after a reply the output limit cut off.
CONTINUE_NUDGE = (
    "Your reply was cut off at the output limit. If you were answering, continue exactly where "
    "it stopped, without repeating anything. If you were calling a tool, make the whole call "
    "again with less content."
)
_NOTHING_BEFORE_CUT = "(cut off before any text)"


def _join_cut_off(messages: list[dict], text: str) -> tuple[list[dict], str]:
    """When *text* continues a cut-off reply, the two as one: the messages
    without the half and its reminder, and the whole text."""
    if len(messages) < 2 or messages[-1].get("content") != CONTINUE_NUDGE:
        return messages, text
    half = messages[-2].get("content") or ""
    return messages[:-2], text if half == _NOTHING_BEFORE_CUT else half + text


def _model_node_via_runner(state, coder, messages, runner, has_finalize) -> dict[str, Any]:
    """model_node logic using the runner delegation path."""
    io = coder.io
    iteration = state.get("loop_count", 0)
    max_iterations = state.get("max_loops", 5)

    step_result = runner.run_step(messages, iteration, max_iterations)
    response_text = step_result.raw_response
    clean_text = step_result.clean_text
    new_loop = iteration + 1

    # Build pending_tool_calls from StepResult (with tool_call_ids)
    ids = step_result.tool_call_ids
    pending = []
    for idx, tc in enumerate(step_result.tool_calls):
        entry = {"name": tc.name, "params": dict(tc.params)}
        if idx < len(ids):
            entry["tool_call_id"] = ids[idx]
        else:
            entry["tool_call_id"] = f"tc_{iteration}_{idx}"  # never just tc_N: the next round would repeat it
        pending.append(entry)

    # A call with broken arguments is answered like any other, under its own
    # id. Its arguments go back as {}: providers reject invalid JSON there.
    failed_calls = [
        {"name": fo.tool_name, "params": {}, "tool_call_id": fo.meta["tool_call_id"]}
        for fo in step_result.failed_observations if fo.meta.get("tool_call_id")
    ]
    assistant_tool_message = None
    if pending or failed_calls:
        tool_calls = []
        for tc in pending + failed_calls:
            tool_calls.append({
                "id": tc["tool_call_id"],
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": _serialize_tool_args(tc.get("params", {})),
                },
            })
        assistant_tool_message = {
            "role": "assistant",
            "content": clean_text or None,
            "tool_calls": tool_calls,
        }

    # Process failed normalization observations
    failed_obs: list[dict[str, Any]] = []
    for fo in step_result.failed_observations:
        obs_entry = {
            "tool_name": fo.tool_name,
            "success": False,
            "output": fo.output,
            "error": fo.error,
            "rejected": False,
            "params": {},
            "error_type": fo.meta.get("error_type", ""),
        }
        if fo.meta.get("tool_call_id"):
            obs_entry["tool_call_id"] = fo.meta["tool_call_id"]
        failed_obs.append(obs_entry)
        coder.cur_messages.append(fo.to_message())

    # Sync step store for failed normalization observations
    if failed_obs and step_result.step and runner.step_store:
        step = step_result.step
        if step.status == "parsed":
            for fo in step_result.failed_observations:
                call_id = fo.meta.get("tool_call_id", "")
                tool_meta = {
                    "success": False,
                    "rejected": False,
                    "tool_name": fo.tool_name,
                    "error_type": fo.meta.get("error_type", ""),
                }
                if fo.error:
                    tool_meta["error"] = fo.error
                runner._update_step_after_tool(
                    step,
                    observation=fo.error or fo.output or "",
                    tool_meta=tool_meta,
                    tool_error=True,
                    tool_call_id=call_id,
                )
                if call_id:  # what the history is rebuilt from
                    step.tool_calls.append({
                        "tool_call_id": call_id, "tool_name": fo.tool_name, "arguments": {},
                    })
                    step.tool_results.append({
                        "tool_call_id": call_id, "tool_name": fo.tool_name, "success": False,
                        "content": fo.error, "is_error": True, "rejected": False,
                    })

    if not step_result.tool_calls and not step_result.failed_observations:
        cut_off = step_result.truncated
        if has_finalize:
            if cut_off:
                io.finalize_streaming(response_text, is_intermediate=True)
            else:
                io.finalize_streaming(response_text)

        if iteration == 0:
            coder.cur_messages.append(dict(role="user", content=state.get("user_input", "")))
        before = messages[-2].get("content") if len(messages) >= 2 else None
        messages, whole_text = _join_cut_off(messages, response_text)
        if before and coder.cur_messages and coder.cur_messages[-1].get("content") == before \
                and whole_text != response_text:
            coder.cur_messages.pop()  # the half, now part of the whole
        if cut_off:
            whole_text = whole_text or _NOTHING_BEFORE_CUT
        reply = dict(role="assistant", content=whole_text)
        coder.cur_messages.append(dict(reply))

        if cut_off:
            # Not an answer yet (and no evidence the model is done).
            io.tool_warning("The reply was cut off at the output limit — asking the model to continue.")
            return {
                "phase": "acting",
                "messages": messages + [reply, dict(role="user", content=CONTINUE_NUDGE)],
                "pending_tool_calls": [],
                "loop_count": new_loop,
                "model_finished": False,
                "model_continues": True,
                "round_decisions": [],
            }
        return {
            "phase": "summarizing",
            "messages": messages + [reply],
            "pending_tool_calls": [],
            "loop_count": new_loop,
            "model_finished": True,
            "model_continues": False,
        }

    if has_finalize:
        display_text = clean_text if clean_text else "(used tools)"
        io.finalize_streaming(display_text, is_intermediate=True)

    if iteration == 0:
        coder.cur_messages.append(dict(role="user", content=state.get("user_input", "")))
    display_for_ctx = clean_text if clean_text else "(used tools)"
    coder.cur_messages.append(dict(role="assistant", content=display_for_ctx))

    result: dict[str, Any] = {
        "phase": "acting",
        "messages": messages + [assistant_tool_message or dict(role="assistant", content=response_text)],
        "pending_tool_calls": pending,
        "loop_count": new_loop,
        "model_finished": False,
        "model_continues": not pending,  # only broken calls: they go back to the model
    }
    if not pending:
        result["round_decisions"] = []  # the last round's hints were already given
    if failed_obs:
        result["tool_observations"] = list(state.get("tool_observations", [])) + failed_obs
    return result


def _model_node_fallback(state, coder, messages, has_finalize) -> dict[str, Any]:
    """Original model_node logic — used when no runner is registered."""
    io = coder.io
    iteration = state.get("loop_count", 0)

    response_text = _call_llm(coder, messages)

    from ..tools.parser import parse_xml_tools
    from ..tools.result import ToolCall, TextBlock

    blocks = parse_xml_tools(response_text, coder.tool_registry)
    tool_calls = [b for b in blocks if isinstance(b, ToolCall)]
    text_parts = [b.content.strip() for b in blocks if isinstance(b, TextBlock) and b.content.strip()]

    pending = [{"name": tc.name, "params": dict(tc.params)} for tc in tool_calls]
    new_loop = iteration + 1

    if not tool_calls:
        if has_finalize:
            io.finalize_streaming(response_text)
        if iteration == 0:
            coder.cur_messages.append(dict(role="user", content=state.get("user_input", "")))
        coder.cur_messages.append(dict(role="assistant", content=response_text))
        return {
            "phase": "summarizing",
            "messages": messages + [dict(role="assistant", content=response_text)],
            "pending_tool_calls": [],
            "loop_count": new_loop,
            "model_finished": True,
        }

    if has_finalize:
        clean_text = "\n".join(text_parts) if text_parts else "(used tools)"
        io.finalize_streaming(clean_text, is_intermediate=True)
    if iteration == 0:
        coder.cur_messages.append(dict(role="user", content=state.get("user_input", "")))
    clean_for_ctx = "\n".join(text_parts) if text_parts else "(used tools)"
    coder.cur_messages.append(dict(role="assistant", content=clean_for_ctx))

    return {
        "phase": "acting",
        "messages": messages + [dict(role="assistant", content=response_text)],
        "pending_tool_calls": pending,
        "loop_count": new_loop,
        "model_finished": False,
    }


def parse_tool_calls(state: AgentGraphState) -> dict[str, Any]:
    """Pass-through: tool calls are already parsed in model_node."""
    return {"phase": "tool_running"}


def permission_node(state: AgentGraphState) -> dict[str, Any]:
    """Decide allow/ask/deny for each pending tool call.

    Returns:
      - pending_tool_calls kept -> route to execute
      - pending_tool_calls cleared -> route to deny/summarize
    """
    coder = _get_coder(state)
    if not coder:
        return {}

    from ..permission_service import evaluate as evaluate_permission
    from ..tools.shell_session import session_cwd

    approval = getattr(coder, "_approval", None)
    pending = state.get("pending_tool_calls", [])
    mode = state.get("mode", "act")

    # Both by position in the round: the calls run in the order the model made
    # them (`cd sub`, then `touch x`), whoever approved them.
    needs_approval: list[tuple[int, dict]] = []
    approved: dict[int, dict] = {}
    new_obs: list[dict[str, Any]] = []

    # W5 / H14: operations whose start the journal recorded before an
    # interruption had been approved for exactly these arguments.  They are
    # not asked again — everything else that needs the user is.
    authorized: dict[str, str] = (state.get("recovery") or {}).get("authorized") or {}

    for position, tc in enumerate(pending):
        decision = evaluate_permission(
            mode,
            tc["name"],
            tc.get("params"),
            approval=approval,
            root=getattr(coder, "root", None),
            cwd=session_cwd(coder),
        )
        if decision.behavior == "deny":
            new_obs.append({
                "tool_name": tc["name"],
                "params": tc.get("params", {}),
                "success": False,
                "error": decision.reason,
                "rejected": False,
                "error_type": "permission_denied",
                "summary": f"Tool '{tc['name']}' denied: {decision.reason}",
                "recommended_next": "Try a read-only tool or switch mode.",
                **({"tool_call_id": tc["tool_call_id"]} if tc.get("tool_call_id") else {}),
            })
            coder.io.tool_warning(f"Denied: {tc['name']} — {decision.reason}")
            _record_permission_refusal(state, tc, decision.reason, "permission_denied")
            continue

        if decision.behavior == "ask":
            op_id = str(tc.get("tool_call_id") or "")
            if op_id in authorized and authorized[op_id] == params_digest(tc.get("params")):
                approved[position] = {**tc, "_approval": "recorded"}
            else:
                needs_approval.append((position, tc))
        else:
            approved[position] = {**tc, "_approval": "policy"}

    if needs_approval:
        from contextlib import nullcontext

        from .interrupts import request_tool_approval

        # W4 / H10: the time the user takes to decide is not the run's.
        budget = _budget(state)
        for position, tc in needs_approval:
            handler = coder.tool_coordinator.get(tc["name"])
            desc = handler.description(tc) if handler and hasattr(handler, "description") else tc["name"]
            # a shell command's title is the command itself — no dict repr under it
            params_preview = "" if tc["name"] == "run_shell" else str(tc.get("params", ""))[:200]
            with budget.paused() if budget is not None else nullcontext():
                ok = request_tool_approval(
                    state,
                    tool_name=tc["name"],
                    desc=desc,
                    params_preview=params_preview,
                )
            if ok:
                approved[position] = {**tc, "_approval": "user"}
            else:
                # W6 / H16: a run with nobody to ask (``aicoder exec``) was
                # not rejected by a user — nobody decided.  The observation,
                # the record and the final result all say so.
                unattended = bool(getattr(getattr(coder, "io", None), "unattended", False))
                why = ("No approval: this run has nobody to ask." if unattended
                       else "User rejected the tool call.")
                new_obs.append({
                    "tool_name": tc["name"],
                    "params": tc.get("params", {}),
                    "success": False,
                    "error": why,
                    "rejected": True,
                    "error_type": UNATTENDED if unattended else "user_rejected",
                    "summary": (f"Tool '{tc['name']}' needs an approval nobody can give." if unattended
                                else f"Tool '{tc['name']}' rejected by user."),
                    "recommended_next": "Try an alternative approach.",
                    "files": [],
                    **({"tool_call_id": tc["tool_call_id"]} if tc.get("tool_call_id") else {}),
                })
                _record_permission_refusal(state, tc, why, UNATTENDED if unattended else "user_rejected")

    result: dict[str, Any] = {
        "pending_tool_calls": [approved[position] for position in sorted(approved)],
    }
    # Record rejection as turn-scoped graph state. Do NOT set
    # tool_exec_state.did_reject_tool here: the executor-level flag would
    # turn sibling approved calls in this round into fake "Skipped" failures.
    if any(o.get("rejected") for o in new_obs):
        result["user_rejected_tool"] = True
    if new_obs:
        result["tool_observations"] = list(state.get("tool_observations", [])) + new_obs
    # Refusals outlive the round's observations: the completion judge reads
    # them at the exit (W2), by which time observations are cleared.
    refused = [
        {"tool_name": o.get("tool_name", ""), "reason": o.get("error", ""), "by": _refused_by(o)}
        for o in new_obs
        if o.get("rejected") or o.get("error_type") == "permission_denied"
    ]
    if refused:
        result["rejected"] = list(state.get("rejected", [])) + refused

    return result


def _refused_by(observation: dict) -> str:
    """Who refused a call: the user, the policy — or nobody, because the run
    had nobody to ask."""
    if observation.get("error_type") == UNATTENDED:
        return "unattended"
    return "user" if observation.get("rejected") else "policy"


def _suggest_next_step(result) -> str:
    """Suggest a follow-up action based on tool result."""
    if result.rejected:
        return "User rejected the tool call. Try an alternative approach."
    if not result.success:
        return "Tool failed. Consider: check params, try a different tool, or retry."
    return ""


def _fallback_summary(result) -> str:
    """Generate a fallback summary when meta.summary is empty."""
    if result.rejected:
        return f"Tool '{result.tool_name}' rejected."
    if not result.success:
        return f"Tool '{result.tool_name}' failed: {result.error}"
    return f"Tool '{result.tool_name}' succeeded."


def _result_effects(result) -> list[FileEffect]:
    """Effects reported by one tool result (tolerates stub results)."""
    raw = getattr(result, "effects", None)
    if not isinstance(raw, (list, tuple)):
        meta = getattr(result, "meta", None)
        raw = meta.get("effects", []) if isinstance(meta, dict) else []
    return [FileEffect.from_dict(item) for item in raw]


def _record_effects(coder, effects) -> int:
    """The one place a tool call's effects reach the run-level ledger.

    Returns the number of new valid changes recorded (0 when the coder has
    no real ledger, e.g. stub coders in tests).
    """
    touched = getattr(coder, "touched", None)
    if not isinstance(touched, TouchedFiles):
        return 0
    return touched.apply_effects(effects)


def _no_longer_auto_approved(state: AgentGraphState, coder, tc: dict) -> str:
    """Why a shell command the policy let through must not run after all.

    A round's calls are judged together, before the first one runs.  An
    earlier one may since have moved the shell (``cd ..``) or put a symlink
    in the way, so that this one would act somewhere else.
    """
    if tc.get("name") != "run_shell" or tc.get("_approval") != "policy":
        return ""
    from ..permission_service import evaluate
    from ..tools.shell_session import session_cwd

    decision = evaluate(
        state.get("mode", "act"), "run_shell", tc.get("params"),
        approval=getattr(coder, "_approval", None), root=getattr(coder, "root", None), cwd=session_cwd(coder),
    )
    if decision.behavior == "allow":
        return ""
    return ("Not executed: an earlier command in this round changed where this one would act, "
            "so it needs an approval now. Send it again on its own if it is still wanted.")


def execute_tool_node(state: AgentGraphState) -> dict[str, Any]:
    """Execute approved tool calls via the existing ToolExecutor."""
    coder = _get_coder(state)
    if not coder:
        return {}

    pending = state.get("pending_tool_calls", [])
    if not pending:
        return {}

    from ..tools.result import ToolCall as TC
    from ..tools.result import ToolResult

    observations: list[dict[str, Any]] = list(state.get("tool_observations", []))
    executed: list[dict[str, Any]] = []  # what this node really ran (W4)

    # Resolve runner for step store sync
    from ..runners import get_runner as _get_runner
    runner = _get_runner(run_key(state))

    # Checkpoint recovery: skip already-completed tools
    from ..recovery.checkpoint_guard import get_guard
    guard = get_guard(run_key(state))

    _raise_if_cancelled(coder)
    baselines: dict[str, dict] = dict(state.get("baselines", {}) or {})
    last_changes: list[dict] = list(state.get("last_changes", []) or [])
    # W4 / H10: every call is paid for before it runs; a round that changes
    # no file version and repeats the previous one is a stall.
    budget = _budget(state)
    iteration = state.get("loop_count", 0)
    version_before = _workspace_version(_ledger(coder))
    budget_stop = ""
    # W5 / H14: the run's operation journal — None outside a run
    journal = journal_for(coder)
    if journal is not None:
        journal.iteration = iteration
    for position, tc in enumerate(pending):
        tc_id = tc.get("tool_call_id", "")
        tc_params = tc.get("params", {})
        tc_name = tc["name"]

        # Idempotency: skip execution if already completed (crash recovery)
        if guard and guard.is_completed(tc_name, tc_params, tc_id):
            stored_obs = guard.get_observation(tc_name, tc_params, tc_id)
            if stored_obs:
                stored_obs = dict(stored_obs)
                stored_obs["iteration"] = state.get("loop_count", 0)
                stored_obs.setdefault("params", tc_params if isinstance(tc_params, dict) else {})
                if tc_id:
                    stored_obs["tool_call_id"] = tc_id
                observations.append(stored_obs)
                # A write completed before the crash still counts for this run.
                _record_effects(coder, stored_obs.get("effects"))
                # W5: an operation that had landed before the interruption is
                # written into THIS attempt's log as done — without running it
                if journal is not None and stored_obs.get("recovered"):
                    journal.record_recovered(stored_obs)

                # Emit checkpoint_skip audit event
                store = _get_event_store(state)
                if store is not None:
                    step_id = ""
                    if runner and runner.step_store:
                        last = runner.step_store.last_step()
                        if last:
                            step_id = last.id
                    store.append(
                        iteration=state.get("loop_count", 0),
                        kind="checkpoint_skip",
                        payload={
                            "tool_name": tc_name,
                            "tool_call_id": tc_id,
                            "session_id": state.get("session_id", ""),
                            "step_id": step_id,
                        },
                    )
                continue

        # W4 / H10: the tool budget (and the time limit) is checked before
        # the call.  A refused call is not run — and still gets a result, so
        # the model's tool_calls are never left without an answer.
        if budget is not None:
            stop = budget.check("tool_calls")
            if stop:
                left = pending[position:]
                budget.stop(stop, detail=f"{len(left)} tool call(s) not executed", iteration=iteration)
                reason = (
                    f"Not executed: the run's tool-call budget is used up "
                    f"({budget.tool_calls}/{budget.limits.tool_calls_limit})."
                    if stop == "tool_calls" else
                    "Not executed: the run's time budget is used up."
                )
                for skipped in left:
                    refusal = _not_executed(skipped, reason, "budget_exhausted")
                    observations.append(refusal)
                    _record_refusal(runner, refusal, iteration)
                coder.io.tool_warning(f"BUDGET - {stop} used up; {len(left)} tool call(s) not executed")
                budget_stop = stop
                break
            budget.reserve("tool_calls", iteration)

        # W3 / H09: the first write into a project runs its required test
        # suite ONCE, before anything changes — the baseline that later tells
        # "the change broke it" from "it was already failing".
        if tc_name in ("write_file", "edit_file") and isinstance(tc_params, dict):
            _take_baseline(state, str(tc_params.get("path") or ""), baselines)
            _take_lint_baseline(state, str(tc_params.get("path") or ""), baselines)
            _keep_existing_test(state, str(tc_params.get("path") or ""), baselines)

        # Unified call id: graph tool_call_id flows through ToolCall into the
        # RPC notifications, joining model_call → tool_call → UI across layers.
        # W5: it is also the operation's identity in the journal, and it
        # carries how the call was authorized.
        tool_call = TC()
        tool_call.name = str(tc.get("name", ""))
        tool_call.params = tc.get("params", {})
        tool_call.id = str(tc.get("tool_call_id") or "")
        tool_call.approval = str(tc.get("_approval") or "")
        moved = _no_longer_auto_approved(state, coder, tc)
        if moved:
            result = ToolResult.blocked(tc_name, moved)
        else:
            result = coder.tool_executor.execute(tool_call, skip_permission=True)

        effects = _result_effects(result)
        obs: dict[str, Any] = {
            "tool_name": result.tool_name,
            "success": result.success,
            "output": result.output,
            "error": result.error,
            "rejected": result.rejected,
            "params": tc.get("params", {}),
            "error_type": result.meta.get("error_type", ""),
            "summary": result.meta.get("summary", "") or _fallback_summary(result),
            "recommended_next": result.meta.get("recommended_next", "") or _suggest_next_step(result),
            "files": result.meta.get("files", []),
            "effects": [e.to_dict() for e in effects],
            "iteration": state.get("loop_count", 0),
        }
        # Preserve tool_call_id for FC runner structured message path
        if tc.get("tool_call_id"):
            obs["tool_call_id"] = tc["tool_call_id"]
        observations.append(obs)
        executed.append(obs)

        # Single merge point: this call's effects → run-level TouchedFiles.
        _record_effects(coder, effects)
        real_changes = [e for e in effects if e.is_change]
        if real_changes:
            # What the repair nudge names as "your last change".
            last_changes = [{"path": e.path, "action": e.action, "tool": e.tool} for e in real_changes]

        # WorkingSet: translate the executed call into activity events so the
        # context packer prefers files the current task actually touches.
        ws = getattr(coder, "working_set", None)
        if ws is not None:
            from ..context.working_set import record_tool_event
            record_tool_event(ws, tc_name, tc_params, obs.get("files", []))
            if tc_name in ("edit_file", "write_file") and result.success:
                from ..context.working_set import record_dependency_event
                path = tc_params.get("path", "")
                if path:
                    record_dependency_event(ws, coder, path)

        # Write result into coder messages.
        # For FC runners: store structured records in the step store (tool_results)
        # instead of text-form to_message() which would corrupt the history.
        # The FC history rebuilds structured messages from step data via
        # AgentHistoryRebuilder.build_for_fc().
        if tc.get("tool_call_id") and _is_fc_runner(state):
            # FC path: persist structured data in step, not text in cur_messages
            if runner and runner.step_store:
                step = runner.step_store.last_step()
                if step:
                    step.tool_results.append({
                        "tool_call_id": tc["tool_call_id"],
                        "tool_name": result.tool_name,
                        "success": result.success,
                        "content": result.output or result.error or "",
                        "is_error": not result.success,
                        "rejected": result.rejected,
                    })
            # Also store assistant tool_call record if not already there
            if runner and runner.step_store:
                step = runner.step_store.last_step()
                if step:
                    existing_ids = {tc_r.get("tool_call_id") for tc_r in step.tool_calls}
                    if tc["tool_call_id"] not in existing_ids:
                        step.tool_calls.append({
                            "tool_call_id": tc["tool_call_id"],
                            "tool_name": tc["name"],
                            "arguments": tc.get("params", {}),
                        })
        else:
            # CoT / fallback path: text-form observation is correct
            coder.cur_messages.append(result.to_message())

        # Sync step store: write observation back to the current step.  One
        # event per executed call — a round with several calls has several
        # results (W4: that is what makes the tool-call count exact).
        tool_meta = {
            "success": result.success,
            "rejected": result.rejected,
            "tool_name": result.tool_name,
        }
        if result.error:
            tool_meta["error"] = result.error
        # v1.2: propagate structured fields into event payload
        summary = result.meta.get("summary", "")
        if summary:
            tool_meta["summary"] = summary
        files = result.meta.get("files", [])
        if files:
            tool_meta["files"] = files
        rec_next = result.meta.get("recommended_next", "")
        if rec_next:
            tool_meta["recommended_next"] = rec_next
        error_type = result.meta.get("error_type", "")
        if error_type:
            tool_meta["error_type"] = error_type
        if effects:
            tool_meta["effects"] = [e.to_dict() for e in effects]
        step = runner.step_store.last_step() if runner and runner.step_store else None
        if step is not None and step.status in ("parsed", "observed"):
            runner._update_step_after_tool(
                step,
                observation=result.output or result.error or "",
                tool_meta=tool_meta,
                tool_error=not result.success,
                tool_call_id=tc_id,
            )
        else:
            # W5: a resumed round has no model step yet — the call that asked
            # for these operations was made before the interruption.  The
            # result still goes on the record, or the journal would never
            # learn that the operation finished.
            store = _get_event_store(state)
            if store is not None:
                store.append(
                    iteration=iteration,
                    kind="tool_error" if not result.success else "tool_result",
                    payload={
                        "observation": result.output or result.error or "",
                        "tool_call_id": tc_id,
                        "tool_meta": tool_meta,
                        "resumed": True,
                    },
                )

        # W5 / H14: the result is on disk — save the progress right after
        # it, naming the event it covers.  A process that ends between the
        # two leaves a result the next checkpoint has not folded in yet;
        # the recovery applies it on top ("按事件补齐进度").
        if journal is not None:
            journal.checkpoint(state)

        # Stop if rejected
        if result.rejected:
            coder.io.tool_warning("REJECTED - skipping remaining tools")
            break

        # Stop if too many errors
        if coder.tool_exec_state.too_many_errors:
            coder.io.tool_warning("ERROR LIMIT - stopping")
            break

    result: dict[str, Any] = {
        "tool_observations": observations,
        "pending_tool_calls": [],
        "baselines": baselines,
        "last_changes": last_changes,
    }
    if budget_stop:
        result["budget_stop"] = budget_stop
    elif budget is not None and executed:
        # Same actions, same results, same workspace version as the round
        # before: the model is circling.  Noticed first, stopped next.
        changed = _workspace_version(_ledger(coder)) != version_before
        verdict = budget.observe_round(
            stall_fingerprint(executed), workspace_changed=changed,
            action=stall_action(executed), iteration=iteration,
        )
        if verdict in ("warn", "stalled"):
            result["tool_observations"] = observations + [
                _stall_notice(budget.stall_repeats, budget.limits.max_stall_repeats, budget.stall_action)
            ]
            if verdict == "stalled":
                result["budget_stop"] = "stalled"
    return result


def _workspace_version(ledger) -> tuple:
    """The version of everything the run changed — what "nothing changed"
    means for stall detection."""
    if ledger is None:
        return ()
    return tuple(sorted(ledger.versions.items())), ledger.unresolved, ledger.unseen


def _record_refusal(runner, refusal: dict, iteration: int) -> None:
    """Log a call the budget refused (kind ``tool_skipped``: it is not a tool
    result and must not count as an executed call)."""
    try:
        if runner is not None and runner.step_store is not None:
            step = runner.step_store.last_step()
            runner.step_store.event_store.append(
                iteration=iteration,
                kind="tool_skipped",
                payload={
                    "step_id": step.id if step else "",
                    "tool_name": refusal["tool_name"],
                    "tool_call_id": refusal.get("tool_call_id", ""),
                    "reason": refusal["error"],
                    "code": "budget_exhausted",
                },
            )
    except Exception:
        pass  # the log must not break the stop


def _record_permission_refusal(state: AgentGraphState, tc: dict, reason: str, code: str) -> None:
    """Put a call the policy or the user refused on the record (``tool_skipped``).

    W5 / H14: the process may end before anything else says the call was
    refused; with this line the log does, and a recovery does not ask again
    for something that was already turned down.
    """
    store = _get_event_store(state)
    if store is None or not tc.get("tool_call_id"):
        return
    store.append(
        iteration=state.get("loop_count", 0),
        kind="tool_skipped",
        payload={
            "tool_name": tc["name"],
            "tool_call_id": tc["tool_call_id"],
            "reason": reason,
            "code": code,
        },
    )


def _take_baseline(state: AgentGraphState, path: str, baselines: dict[str, dict]) -> None:
    """Run a project's required test suite once, before the first write into
    it (W3 / H09).

    Only projects whose required checks include a test suite pay for this.
    The result is kept apart from ``verification_results`` — it speaks about
    the state BEFORE the change, so it is never evidence for or against the
    final version; it is what later failures are compared with.
    """
    if not path or not any(c in TEST_CHECKS for c in _required_checks(state)):
        return
    from ..permission_service import evaluate_command
    from ..verification.planner import plan_verification_tasks
    from ..verification.types import VerificationResult

    root = state.get("root", ".")
    mode = state.get("mode", "act")
    digest = file_digest(os.path.join(root, path)) or ""
    tasks = plan_verification_tasks(
        [path], root=root, mode=mode, file_versions={path: digest},
        required_checks=_required_checks(state), stage="final",
    )
    coder = _get_coder(state)
    approval = getattr(coder, "_approval", None) if coder else None
    event_store = _get_event_store(state)
    for task in tasks:
        if task.task_id not in TEST_CHECKS or not task.required:
            continue  # only the test suite the project MUST pass gets a baseline
        key = _baseline_key(task.task_id, task.project)
        if key in baselines:
            continue
        task.files = {}  # about the pre-change state, not about any version of the change
        decision = evaluate_command(
            mode, task.argv, cwd=task.cwd or root, approval=approval, root=root,
        )
        if decision.allowed:
            result = _run_tasks(coder, [task], root=root).results[0]
        else:
            result = VerificationResult.not_run(task, "not_authorized", decision.reason)
        baselines[key] = {
            "task_id": task.task_id, "project": task.project, "status": result.status,
            "reason": result.reason, "error_message": result.error_message,
            "failing": result.failing_tests, "signature": result.signature,
        }
        if event_store:
            event_store.append(
                iteration=state.get("loop_count", 0),
                kind="baseline_result",
                payload={**result.to_dict(), "failing_tests": result.failing_tests,
                         "purpose": "before the first write of this run"},
            )


def _take_lint_baseline(state: AgentGraphState, path: str, baselines: dict[str, dict]) -> None:
    """Lint a Python file once, before the run first writes it: what is
    found now is not reported as a problem of the change later."""
    root = state.get("root", ".")
    coder = _get_coder(state)
    ledger = _ledger(coder)
    full = os.path.join(root, path)
    rel = relative_path(full, root)
    if not rel.endswith(".py") or not os.path.isfile(full) or rel in (ledger.versions if ledger else {}):
        return
    from ..permission_service import evaluate_command
    from ..verification.planner import plan_verification_tasks

    mode = state.get("mode", "act")
    tasks = plan_verification_tasks(
        [rel], root=root, mode=mode, file_versions={rel: file_digest(full) or ""},
        required_checks=_required_checks(state),
    )
    event_store = _get_event_store(state)
    for task in tasks:
        key = _baseline_key(task.task_id, task.project)
        entry = baselines.get(key) or {}
        if task.task_id != "lint" or rel in entry.get("paths", ()):
            continue
        decision = evaluate_command(
            mode, task.argv, cwd=task.cwd or root,
            approval=getattr(coder, "_approval", None) if coder else None, root=root,
        )
        if not decision.allowed:
            continue
        task.files = {}  # about the pre-change state, not about any version of the change
        result = _run_tasks(coder, [task], root=root).results[0]
        if not result.ran:
            continue  # no linter here: there will be no later result to compare
        names = [f.get("test", "") for f in result.failures]
        failing = list(dict.fromkeys([*entry.get("failing", ()), *names]))
        baselines[key] = {
            "task_id": task.task_id, "project": task.project,
            "status": "failed" if failing else result.status,
            "reason": result.reason, "error_message": result.error_message,
            "failing": failing, "signature": result.signature,
            "paths": [*entry.get("paths", ()), rel],
        }
        if event_store and names:
            event_store.append(
                iteration=state.get("loop_count", 0),
                kind="baseline_result",
                payload={**result.to_dict(), "failing_tests": names, "paths": [rel],
                         "purpose": "before the first write of this file"},
            )


_EXISTING_TESTS = KEPT_TESTS + "@."


def _keep_existing_test(state: AgentGraphState, path: str, baselines: dict[str, dict]) -> None:
    """Record what a test file holds before the run first edits it — the
    judge's reference where git has none (no repository, uncommitted work)."""
    root = state.get("root", ".")
    ledger = _ledger(_get_coder(state))
    rel = relative_path(os.path.join(root, path), root)
    kept = (baselines.get(_EXISTING_TESTS) or {}).get("tests") or {}
    if not path or rel in kept or rel in (ledger.versions if ledger else {}):
        return
    record = take_snapshot(root, rel)
    if record is None:
        return
    entry = {"task_id": KEPT_TESTS, "project": "", "status": "recorded", "tests": {**kept, rel: record}}
    baselines[_EXISTING_TESTS] = entry
    event_store = _get_event_store(state)
    if event_store:
        event_store.append(
            iteration=state.get("loop_count", 0), kind="baseline_result",
            payload={**entry, "tests": {rel: record}, "purpose": "before the first edit of this test file"},
        )


def _altered_tests(state: AgentGraphState, coder, changed: list[str]) -> list[str]:
    from ..runners import get_run

    run = get_run(coder_run_key(coder)) if coder else None
    baseline = getattr(run, "baseline", None)
    kept = ((state.get("baselines") or {}).get(_EXISTING_TESTS) or {}).get("tests") or {}
    return altered_tests(state.get("root", "."), changed, baseline if isinstance(baseline, dict) else None, kept)


def _changed_versions(observations: list[dict[str, Any]]) -> dict[str, str]:
    """Files this round really changed: relative path -> digest after the write.

    Only structured ``effects`` count.  ``files`` is deliberately ignored —
    it lists what a read-only tool looked up, and a lookup changes nothing.
    Later effects win, so the value is the version the file was left in.
    """
    changed: dict[str, str] = {}
    for obs in observations:
        for raw in obs.get("effects", []) or ():
            effect = FileEffect.from_dict(raw)
            if effect.is_change and effect.path:
                changed[effect.path] = effect.after
    return changed


def _effect_tools(observations: list[dict[str, Any]]) -> str:
    tools = sorted({
        FileEffect.from_dict(raw).tool
        for obs in observations
        for raw in obs.get("effects", []) or ()
        if FileEffect.from_dict(raw).is_change and FileEffect.from_dict(raw).tool
    })
    return ", ".join(tools)


def _reusable_result(task, prior_rounds: list[dict]) -> dict | None:
    """An earlier result about exactly the file versions *task* would check.

    Dedup is by file version: the same (check, {path: digest}) pair is not
    run twice, while a file that changed since is always checked again — its
    result is never inherited from another version.  Only outcomes that say
    something about those versions are reused (passed / failed / refused);
    environment errors (timeout, missing tool) are retried.
    """
    if not task.files:
        return None
    for round_dict in prior_rounds:
        for r in round_dict.get("results", []):
            if r.get("task_id") != task.task_id or not r.get("files"):
                continue
            reusable = r.get("status") in ("passed", "failed") or r.get("reason") == "not_authorized"
            if reusable and dict(r["files"]) == dict(task.files):
                return dict(r)
    return None


def verify_node(state: AgentGraphState) -> dict[str, Any]:
    """Run post-action verification for the files this round really changed.

    The cheap checks — see :func:`_run_checks`; the judge runs the expensive
    ones (a project's test suite) on the final versions before the run ends.
    """
    return _run_checks(state, state.get("tool_observations", []), "after_write")


def _baseline_key(task_id: str, project: str) -> str:
    return f"{task_id}@{project or '.'}"


def _run_checks(state: AgentGraphState, observations: list[dict], stage: str) -> dict[str, Any]:
    """Verify the files named in *observations*' ``effects`` — W1 / H03,
    per project (W3 / H07).

    The order matters:

      1. trigger   only real changes (``effects``) start a check; a lookup
                   or an identical rewrite starts none
      2. place     every changed file belongs to a project; a file that
                   cannot be placed is recorded with the reason
      3. bind      every check is tied to the sha256 of the files on disk
      4. dedupe    a (check, file versions) pair with a result is not re-run;
                   a new version is never given an old result
      5. authorize each command goes through permission_service BEFORE any
                   process is spawned; a refused command is recorded, never
                   executed, and never counts as a pass
      6. run       argv + cwd, no shell; missing interpreter / tool, timeout
                   and cwd errors are recorded as reasons, not as code failures
      7. attribute a failing test that already failed before the run (the
                   baseline) is marked pre-existing, not blamed on the change

    ``stage`` is ``"after_write"`` (cheap checks, after every write) or
    ``"final"`` (everything a project requires, before the run ends).

    Results are stored as structured dicts in state['verification_results']
    and emitted as ``verification_*`` events when an event store is
    available.  Verification failures feed the recovery decision engine.
    """
    mode = state.get("mode", "act")
    iteration = state.get("loop_count", 0)
    root = state.get("root", ".")

    changed = _changed_versions(observations)
    if not changed:
        return {"phase": "verifying"}
    _raise_if_cancelled(_get_coder(state))

    # W4 / H10: a check is work too.  Out of time, nothing is started; the
    # judge then reports the run as stopped by its time budget, with the
    # checks that are missing listed as unmet.
    budget = _budget(state)
    if budget is not None and budget.check() == "time":
        budget.stop("time", detail="verification not started", iteration=iteration)
        store = _get_event_store(state)
        if store is not None:
            store.append(iteration=iteration, kind="verification_suppressed",
                         payload={"task_id": "*", "reason": "time_budget", "files": dict(changed)})
        return {"phase": "verifying", "budget_stop": "time"}

    from ..verification.policy import VerificationPolicy
    from ..verification.planner import (
        format_failure_feedback,
        format_not_run_feedback,
        plan_verification_tasks,
        unplaced_changes,
    )
    from ..verification.project import TEST_CHECKS
    from ..verification.types import VerificationRound, VerificationResult
    from ..permission_service import evaluate_command

    event_store = _get_event_store(state)

    def suppressed(task_id: str, reason: str, files: dict[str, str], **extra: Any) -> None:
        if event_store:
            event_store.append(
                iteration=iteration,
                kind="verification_suppressed",
                payload={"task_id": task_id, "reason": reason, "files": dict(files), **extra},
            )

    # Bind the checks to what is on disk right now — that is the version the
    # verifier will look at.  A file that vanished since the write is not
    # checked, and the omission is recorded rather than silently dropped.
    versions: dict[str, str] = {}
    for path, claimed in changed.items():
        actual = file_digest(os.path.join(root, path))
        if actual is None:
            suppressed("*", "file_missing", {path: claimed})
        else:
            versions[path] = actual
    if not versions:
        return {"phase": "verifying"}

    policy = VerificationPolicy()
    required = _required_checks(state)
    # Everything the run has changed so far, at its current version: a check
    # that looks at a whole project speaks about all of it, not only about
    # the files of this round.
    ledger = _ledger(_get_coder(state))
    run_files: dict[str, str] = {}
    for path in (ledger.versions if ledger else {}):
        current = file_digest(os.path.join(root, path))
        if current:
            run_files[path] = current
    tasks = plan_verification_tasks(
        list(versions), root=root, mode=mode, policy=policy, file_versions=versions,
        required_checks=required, stage=stage, run_files=run_files,
    )
    # A file no check could be planned for is said so — never dropped.
    for item in unplaced_changes(list(versions), root):
        suppressed(item["path"], item["reason"], {item["path"]: versions.get(item["path"], "")},
                   detail=item["detail"])
    if not tasks:
        return {"phase": "verifying"}

    prior = state.get("verification_results", [])
    coder = _get_coder(state)
    approval = getattr(coder, "_approval", None) if coder else None

    # Decide, for every planned task, whether it may run — before any spawn.
    planned: list[tuple[Any, VerificationResult | None]] = []
    for task in tasks:
        earlier = _reusable_result(task, prior)
        if earlier is not None:
            reused = VerificationResult.from_dict(earlier)
            reused.reused = True
            reused.duration_ms = 0
            planned.append((task, reused))
            suppressed(task.task_id, "same_file_version", task.files)
            continue
        decision = evaluate_command(
            mode, task.argv, cwd=task.cwd or root, approval=approval, root=root,
        )
        if decision.allowed:
            planned.append((task, None))
        else:
            planned.append((task, VerificationResult.not_run(task, "not_authorized", decision.reason)))
            suppressed(task.task_id, "not_authorized", task.files, detail=decision.reason)

    to_run = [task for task, outcome in planned if outcome is None]
    if event_store:
        event_store.append(
            iteration=iteration,
            kind="verification_started",
            payload={
                "task_count": len(to_run),
                "tasks": [{"task_id": t.task_id, "argv": list(t.argv), "cwd": t.cwd} for t in to_run],
                "changed_files": versions,
                "mode": mode,
                "reused_count": sum(1 for _, o in planned if o is not None and o.reused),
                "not_authorized_count": sum(
                    1 for _, o in planned if o is not None and not o.reused
                ),
            },
        )

    run_results = iter(_run_tasks(coder, to_run, root=root, changed_files=list(versions)).results)
    round_ = VerificationRound(
        results=[outcome if outcome is not None else next(run_results) for _, outcome in planned],
        triggered_by=_effect_tools(observations),
    )

    # Attribute failures: a test that already failed, or a lint problem that
    # was already there, before the first write is not what the change broke.
    baselines: dict[str, dict] = state.get("baselines", {}) or {}
    for vr in round_.results:
        if vr.status == "failed" and (vr.task_id in TEST_CHECKS or vr.task_id == "lint"):
            base = baselines.get(_baseline_key(vr.task_id, vr.project)) or {}
            known = set(base.get("failing") or [])
            if base.get("status") == "failed":
                names = [f.get("test", "") for f in vr.failures] if vr.task_id == "lint" else vr.failing_tests
                vr.preexisting = [t for t in names if t in known]

    round_dict = round_.to_dict()

    existing_vr = list(prior)
    existing_vr.append(round_dict)

    result: dict[str, Any] = {
        "phase": "verifying",
        "verification_results": existing_vr,
    }
    round_decisions: list[dict] = []

    # Emit individual verification_result events
    if event_store:
        for vr in round_.results:
            event_store.append(
                iteration=iteration,
                kind="verification_result",
                payload=vr.to_dict(),
            )

    # Edit-Verify loop: tell the model what actually happened.
    #  - failed checks   -> diagnostics to repair
    #  - a required check that did not run -> an explicit "NOT verified"
    #    notice, so the model cannot mistake a refused / broken check for a
    #    pass.  Optional checks that were not authorized stay in the events
    #    only — telling the model would just make it ask for them.
    failed = [r.to_dict() for r in round_.results if r.status == "failed"]
    must_fix = [r for r in failed if r.get("required", True)]
    failure_text = format_failure_feedback({"results": failed})
    not_run = [
        r.to_dict() for r in round_.results
        if r.status in ("skipped", "error") and r.required
    ]
    notices = [text for text in (
        failure_text,
        format_not_run_feedback({"results": not_run}),
    ) if text]
    if notices:
        obs = list(observations)
        obs.append({
            "tool_name": "verification",
            # Always a failure-style observation: observe_tool_result only
            # renders `error` when success is False, and a notice exists
            # only when something is wrong (failed, or not verified).
            "success": False,
            "output": "",
            "error": "\n\n".join(notices),
            "rejected": False,
            "params": {},
            "summary": (
                f"verification failed ({len(failed)} failed, {len(not_run)} not run)"
                if failure_text else f"verification not run ({len(not_run)} checks)"
            ),
            "recommended_next": (
                "Fix the reported issues, then verify again." if must_fix
                else "Do not claim the change is verified." if not_run
                else "Fix only what your change caused."
            ),
            "files": [],
            "effects": [],
            "iteration": iteration,
        })
        result["tool_observations"] = obs

    # Run recovery decisions for real check failures (a check that did not
    # run says nothing about the code, so there is nothing to recover).
    if failed:
        coder = _get_coder(state)
        ws = getattr(coder, "working_set", None) if coder else None
        if ws is not None:
            ws.record_many(list(versions), "error")

        from ..recovery.engine import decide_recovery_action
        from ..recovery.policy import RecoveryContext, RecoveryPolicy

        recovery_policy = RecoveryPolicy()
        recovery_decisions = list(state.get("recovery_decisions", []))
        round_decisions: list[dict] = []  # this round only (W2): routing and
        # model hints must not re-read earlier rounds' decisions.

        # Resolve current step_id for traceability
        from ..runners import get_runner as _get_runner
        _runner = _get_runner(run_key(state))
        step_id = ""
        if _runner and _runner.step_store:
            last = _runner.step_store.last_step()
            if last:
                step_id = last.id

        for vr in round_.results:
            if vr.status != "failed":
                continue
            # rounds that failed only on what was there before were no attempt
            earlier = sum(
                1 for rd in state.get("verification_results", [])
                if any(r.get("task_id") == vr.task_id and r.get("status") == "failed"
                       and not preexisting_only(r)
                       for r in rd.get("results", []))
            )
            ctx = RecoveryContext(
                error_type="verification_failed",
                retry_count=earlier,
                task_id=vr.task_id,
                is_required=vr.required,
                detail=vr.error_message or vr.output_preview,
                failure_class="preexisting" if preexisting_only(vr.to_dict()) else "new",
            )
            decision = decide_recovery_action(ctx, recovery_policy)
            decision.source_step_id = step_id
            decision.verification_task = vr.task_id
            if vr.failures:
                # the diagnostics themselves are the guidance; a stock hint
                # after them would only be noise
                decision.next_hint = ""
            recovery_decisions.append(decision.to_dict())
            round_decisions.append(decision.to_dict())

            # Emit recovery_decision event
            if event_store:
                event_store.append(
                    iteration=iteration,
                    kind="recovery_decision",
                    payload=decision.to_dict(),
                )

        result["recovery_decisions"] = recovery_decisions
        # Recovery may ask the loop to halt; the judge then gives the model
        # no further repair chances (W2 / H06).
        result["halt_requested"] = any(d.get("action") == "halt" for d in round_decisions)

    result["round_decisions"] = round_decisions

    # Emit verification_finished
    if event_store:
        event_store.append(
            iteration=iteration,
            kind="verification_finished",
            payload={
                "all_passed": round_.all_passed,
                "pass_count": round_.pass_count,
                "fail_count": round_.fail_count,
                "error_count": round_.error_count,
                "skip_count": round_.skip_count,
                "executed_count": len(round_.executed),
            },
        )

    # Emit recovery_routed event for traceability
    # This runs in verify_node so it fires regardless of whether
    # route_after_verify is called through the graph or directly.
    if event_store:
        decisions = round_decisions
        target = "continue"
        route_reason = "all_passed" if round_.all_passed else "has_retry_or_fallback"
        if decisions:
            for d in reversed(decisions):
                if d.get("action") == "halt":
                    target = "halt"
                    route_reason = d.get("reason", "halt")
                    break
        event_store.append(
            iteration=iteration,
            kind="recovery_routed",
            payload={
                "target": target,
                "reason": route_reason,
                "decision_count": len(decisions),
                "session_id": state.get("session_id", ""),
            },
        )

    # W5 / H14: verification results are progress too — save them with the rest
    journal = journal_for(_get_coder(state))
    if journal is not None:
        journal.checkpoint(state)

    return result


def route_after_verify(state: AgentGraphState) -> str:
    """After verify_node: halt on unrecoverable failures, else continue.

    Inspects recovery_decisions written by verify_node:
    - Any ``"halt"`` decision -> route to summarize (stop the loop).
    - Otherwise -> continue to observe_tool_result (retry/fallback path).

    Writes ``last_recovery_route`` to state and emits ``recovery_routed``
    event for auditability.
    """
    decisions = state.get("round_decisions", state.get("recovery_decisions", []))

    if not decisions:
        state["last_recovery_route"] = {
            "target": "continue",
            "reason": "no_recovery_decisions",
            "decision_count": 0,
            "session_id": state.get("session_id", ""),
        }
        _emit_recovery_routed(state, "continue", "no_recovery_decisions", 0)
        return "continue"

    # Determine route from latest decisions
    target = "continue"
    reason = "all_retry_or_fallback"
    for d in reversed(decisions):
        if d.get("action") == "halt":
            target = "halt"
            reason = d.get("reason", "halt_decision")
            break

    state["last_recovery_route"] = {
        "target": target,
        "reason": reason,
        "decision_count": len(decisions),
        "session_id": state.get("session_id", ""),
    }

    _emit_recovery_routed(state, target, reason, len(decisions))
    return target


def _emit_recovery_routed(
    state: AgentGraphState,
    target: str,
    reason: str,
    decision_count: int,
) -> None:
    """Emit a recovery_routed event for tracing."""
    event_store = _get_event_store(state)
    if not event_store:
        return
    iteration = state.get("loop_count", 0)
    event_store.append(
        iteration=iteration,
        kind="recovery_routed",
        payload={
            "target": target,
            "reason": reason,
            "decision_count": decision_count,
            "session_id": state.get("session_id", ""),
        },
    )


def _get_event_store(state: AgentGraphState):
    """Get the event store from the runner's step store, if available."""
    try:
        from ..runners import get_runner as _get_runner
        runner = _get_runner(run_key(state))
        if runner and hasattr(runner, "step_store") and runner.step_store:
            return runner.step_store.event_store
    except Exception:
        pass
    return None


def observe_tool_result(state: AgentGraphState) -> dict[str, Any]:
    """Write tool results back into messages and prepare for next model call.

    For FC runner: produces structured tool messages with tool_call_id.
    For CoT runner / fallback: produces textual user observations.
    """
    observations = state.get("tool_observations", [])
    messages = list(state.get("messages", []))

    is_fc = _is_fc_runner(state)

    for obs in observations:
        if is_fc and obs.get("tool_call_id"):
            # FC structured path: tool message with tool_call_id
            if obs.get("rejected"):
                content = "User rejected the tool call."
            elif obs.get("success"):
                content = obs.get("output", "")
            else:
                content = f"FAILED: {obs.get('error', '')}"
            messages.append({
                "role": "tool",
                "tool_call_id": obs["tool_call_id"],
                "content": content,
            })
        else:
            # CoT / fallback path: textual observation
            label = f"[{obs['tool_name']}]"
            if obs.get("rejected"):
                text = f"{label} REJECTED by user."
            elif obs.get("success"):
                output = obs.get("output", "").strip()
                text = f"{label} Result:\n{output}" if output else f"{label} OK (no output)."
            else:
                text = f"{label} FAILED:\n{obs.get('error', '')}"
            messages.append(dict(role="user", content=text))

    # Merge recovery hints from this round's recovery decisions
    decisions = state.get("round_decisions", state.get("recovery_decisions", []))
    hints = [
        d["next_hint"] for d in decisions
        if d.get("action") in ("retry", "fallback") and d.get("next_hint")
    ]
    if hints:
        hint_text = "Recovery guidance: " + "; ".join(hints)
        messages.append({"role": "user", "content": hint_text})

    return {
        "messages": messages,
        "tool_observations": [],
    }


def _is_fc_runner(state: AgentGraphState) -> bool:
    """Check whether the current runner is function-calling type."""
    from ..runners import get_runner as _get_runner
    runner = _get_runner(run_key(state))
    if runner and hasattr(runner, "_runner_type"):
        return runner._runner_type() == "function-calling"
    return False


def _serialize_tool_args(params: dict[str, Any]) -> str:
    """Serialize tool params for assistant.tool_calls history."""
    try:
        import json
        return json.dumps(params or {})
    except (TypeError, ValueError):
        return str(params or {})


# ---------------------------------------------------------------------------
# Nodes: shared
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Completion judge — every loop exit goes through here (W2 / H06)
# ---------------------------------------------------------------------------

def _required_checks(state: AgentGraphState) -> tuple[str, ...]:
    return tuple(state.get("required_checks") or CompletionPolicy().default_required_checks)


def _all_results(rounds: list[dict]) -> list[dict]:
    """Every verification result of the run, in time order."""
    return [r for round_dict in rounds for r in round_dict.get("results", [])]


def _unverified_paths(state: AgentGraphState, rounds: list[dict], versions: dict[str, str]) -> list[str]:
    """Changed files whose CURRENT on-disk version no applicable required
    check has spoken about — never checked, or changed since the last check."""
    results = _all_results(rounds)
    required = _required_checks(state)
    root = state.get("root", ".")
    out: list[str] = []
    for path in versions:
        current = file_digest(os.path.join(root, path))
        if not current:
            continue  # gone: the judge reports it as stale
        for check_id in required:
            if not check_applies(check_id, path):
                continue
            covered = any(
                r.get("task_id") == check_id and (r.get("files") or {}).get(path) == current
                for r in results
            )
            if not covered:
                out.append(path)
                break
    return out


def _ledger(coder) -> TouchedFiles | None:
    touched = getattr(coder, "touched", None)
    return touched if isinstance(touched, TouchedFiles) else None


def _rejections(state: AgentGraphState) -> list[dict]:
    """Tool calls the user or the policy refused during this run."""
    recorded = list(state.get("rejected") or [])
    seen = {(r.get("tool_name"), r.get("reason")) for r in recorded}
    for obs in state.get("tool_observations", []):
        entry = None
        if obs.get("rejected"):
            entry = {"tool_name": obs.get("tool_name", ""), "reason": obs.get("error", ""),
                     "by": _refused_by(obs)}
        elif obs.get("error_type") == "permission_denied":
            entry = {"tool_name": obs.get("tool_name", ""), "reason": obs.get("error", ""), "by": "policy"}
        if entry and (entry["tool_name"], entry["reason"]) not in seen:
            seen.add((entry["tool_name"], entry["reason"]))
            recorded.append(entry)
    return recorded


def _last_model_text(state: AgentGraphState) -> str:
    """What the model said in its latest reply ("" when it only called tools)."""
    for message in reversed(list(state.get("messages") or [])):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        return ""
    return ""


def _declined_change(state: AgentGraphState) -> bool:
    """Did the model, asked to make the change, end its reply with the line
    that says the request needs none? Only after the judge asked."""
    if int(state.get("nudges_used", 0) or 0) <= 0:
        return False
    return ends_with_decline(_last_model_text(state))


def _run_view(state: AgentGraphState, coder, rounds: list[dict]) -> RunView:
    """Snapshot the run as plain data for the pure judge."""
    ledger = _ledger(coder)
    versions = dict(ledger.versions) if ledger else {}
    root = state.get("root", ".")
    exec_state = getattr(coder, "tool_exec_state", None) if coder else None
    io = getattr(coder, "io", None) if coder else None
    # W4 / H10: what stopped the run, if a budget did
    budget = _budget(state)
    budget_stop = str(state.get("budget_stop") or "")
    budget_used: dict = {}
    stall_action, stall_repeats = "", 0
    if budget is not None:
        budget_stop = budget_stop or budget.stopped
        budget_used = _budget_used(budget)
        stall_action, stall_repeats = budget.stall_action, budget.stall_repeats
    return RunView(
        mode=state.get("mode", "act"),
        expect_change=state.get("expect_change"),
        required_checks=_required_checks(state),
        changed_files=versions,
        on_disk={p: (file_digest(os.path.join(root, p)) or "") for p in versions},
        # ``TouchedFiles`` is falsy when it lists no file — an empty change
        # set is still a ledger, and its unknown-scope count is real
        unresolved_changes=ledger.unresolved if ledger is not None else 0,
        unseen_commands=ledger.unseen if ledger is not None else 0,
        altered_tests=_altered_tests(state, coder, list(versions)),
        allow_test_changes=bool(state.get("allow_test_changes", False)),
        checks=_all_results(rounds),
        repair_rounds=sum(
            1 for rd in rounds
            if any(r.get("status") == "failed" and r.get("required", True) for r in rd.get("results", []))
        ),
        rejections=_rejections(state),
        model_finished=bool(state.get("model_finished", False)),
        loops_used=int(state.get("loop_count", 0) or 0),
        max_loops=int(state.get("max_loops", 0) or 0)
        or (budget.limits.model_calls_limit if budget is not None else 0),
        nudges_used=int(state.get("nudges_used", 0) or 0),
        halted=bool(state.get("halt_requested", False)),
        tool_error_limit=getattr(exec_state, "too_many_errors", False) is True,
        baselines=dict(state.get("baselines", {}) or {}),
        last_change=list(state.get("last_changes", []) or []),
        repair_key=str((state.get("completion") or {}).get("repair_key") or ""),
        budget_stop=budget_stop,
        budget_used=budget_used,
        stall_action=stall_action,
        stall_repeats=stall_repeats,
        unattended=bool(getattr(io, "unattended", False)),
        declined_change=_declined_change(state),
    )


def judge_node(state: AgentGraphState) -> dict[str, Any]:
    """Decide, from evidence, whether the run may end as a success.

    (1) Re-verify the files that changed since their last check, so the
        verdict rests on the final versions.  (2) Snapshot the run.
    (3) Let the pure judge decide: ``running`` sends the model one more
    message and routes back to model_node; anything else routes to
    summarize_node, which only outputs and archives.
    """
    coder = _get_coder(state)
    updates: dict[str, Any] = {"phase": "judging"}
    rounds = list(state.get("verification_results", []))

    ledger = _ledger(coder)
    versions = dict(ledger.versions) if ledger else {}
    if versions:
        # Files whose final version no applicable required check has spoken
        # about — never checked, changed since, or still waiting for the
        # checks that only run here (a project's test suite).
        unverified = _unverified_paths(state, rounds, versions)
        if unverified:
            root = state.get("root", ".")
            probe = {**state, "tool_observations": [{
                "tool_name": "completion", "success": True, "files": [],
                "effects": [{
                    "action": "modified", "path": path, "before": "",
                    "after": file_digest(os.path.join(root, path)) or "", "tool": "completion",
                } for path in unverified],
            }]}
            fresh = _run_checks(probe, probe["tool_observations"], "final")
            if "verification_results" in fresh:
                rounds = list(fresh["verification_results"])
                updates["verification_results"] = rounds
            for key in ("recovery_decisions", "round_decisions"):
                if fresh.get(key):
                    updates[key] = fresh[key]

    view = _run_view(state, coder, rounds)
    # W4 / H10: the repair budget is a run setting now
    budget = _budget(state)
    policy = CompletionPolicy(max_repair_rounds=budget.limits.max_repairs) if budget is not None else None
    if budget is not None:
        budget.note_repairs(view.repair_rounds)
    verdict = evaluate_completion(view, policy)
    if verdict.running and budget is not None:
        # A reminder — "change it", "repair it" — is one more model call.  The
        # judge does not grant what the run cannot pay for.
        stop = budget.check("model_calls")
        if stop:
            budget.stop(stop, detail=f"the judge wanted to continue ({verdict.finish_reason})",
                        iteration=state.get("loop_count", 0))
            view.budget_stop = stop
            view.budget_used = _budget_used(budget)
            verdict = evaluate_completion(view, policy)
    if verdict.status == "budget_exhausted" and budget is not None and not budget.stopped:
        # The loop cap can be reached without a refusal (the last allowed call
        # asked for tools): the record still names what stopped the run.
        budget.stop(BUDGET_DIMENSIONS.get(verdict.finish_reason, "model_calls"),
                    iteration=state.get("loop_count", 0))
    updates["completion"] = verdict.to_dict()
    if verdict.running:
        updates["messages"] = list(state.get("messages", [])) + [
            {"role": "user", "content": verdict.nudge},
        ]
        if verdict.finish_reason == "continue_make_change":
            # a repair round is counted by the failed check that caused it,
            # not by the reminder that announced it
            updates["nudges_used"] = view.nudges_used + 1
    return updates


def route_after_judge(state: AgentGraphState) -> str:
    """After judge_node: back to the model while the verdict says running."""
    if (state.get("completion") or {}).get("status") == "running":
        return "running"
    return "finalize"


# ---------------------------------------------------------------------------
# finalize: output and archive — the verdict has already been made
# ---------------------------------------------------------------------------

def _run_result(state: AgentGraphState, coder, verdict: dict, final: str, status: str) -> RunResult:
    """Assemble the run's structured result from the verdict and the ledger."""
    from ..events.serializer import event_to_dict
    from ..runners import get_run

    run = get_run(run_key(state))
    ledger = _ledger(coder)
    rounds = state.get("verification_results", []) or []
    result = RunResult(
        run_id=run.run_id if run else run_key(state),
        status=status,
        finish_reason=verdict.get("finish_reason", ""),
        final_response=final,
        reason=verdict.get("reason", ""),
        session_id=run.session_id if run else str(state.get("session_id", "") or ""),
        task_id=run.task_id if run else str(state.get("task_id", "") or ""),
        turn_id=run.turn_id if run else str(state.get("turn_id", "") or ""),
        changed_files=dict(ledger.versions) if ledger is not None else {},
        unresolved_changes=ledger.unresolved if ledger is not None else 0,
        unseen_commands=ledger.unseen if ledger is not None else 0,
        checks=list(verdict.get("evidence", [])),
        unmet=list(verdict.get("unmet", [])),
        rejected=_rejections(state),
        repair_rounds=sum(
            1 for rd in rounds
            if any(r.get("status") == "failed" and r.get("required", True) for r in rd.get("results", []))
        ),
        preexisting_failures=[
            {"project": b.get("project", ""), "task_id": b.get("task_id", ""),
             "status": b.get("status", ""), "tests": list(b.get("failing") or []),
             "reason": b.get("reason", "")}
            for b in (state.get("baselines", {}) or {}).values()
            if b.get("task_id") not in ("lint", KEPT_TESTS)  # neither says that a test failed
        ],
        phase="done",
        resumed_from=str(getattr(run, "resumed_from", "") or "") if run is not None else "",
    )
    if run is not None:
        result.started_at = run.started_at
        store = getattr(run, "step_store", None)
        events = getattr(getattr(store, "event_store", None), "all_events", list)() or []
        result.usage = Usage.from_events(
            event_to_dict(e) for e in events if getattr(e, "run_id", "") == run.run_id
        )
    # W4 / H10: what the run was allowed and what it used; the tracker's
    # tool count is the exact one (one per executed call, either runner).
    budget = _budget(state)
    if budget is not None:
        result.budget = budget.snapshot()
        result.usage.tool_calls = budget.tool_calls
    result.finished_at = time.time()
    result.started_at = result.started_at or result.finished_at
    result.duration_ms = int((result.finished_at - result.started_at) * 1000)
    return result


def _auto_commit_if_allowed(coder, result: RunResult) -> None:
    """Commit exactly a succeeded, fully attributed change.

    Never when the run did not succeed, when an operation may have
    changed anything (its scope is unknown), or when a changed file already
    had uncommitted changes before the run — that is the user's work, and
    it stays in the working tree for review.
    """
    if not result.changed_files or not getattr(coder, "auto_commits", False):
        return
    if getattr(coder, "repo", None) is None:
        return
    reasons: list[str] = []
    if result.status != "succeeded":
        reasons.append(f"status is {result.status}; only a succeeded run is committed")
    if result.unresolved_changes:
        reasons.append("a shell command may have changed files; the scope is unknown")
    from ..runners import get_run
    run = get_run(coder_run_key(coder))
    overlap = sorted(set(result.changed_files) & set(getattr(run, "user_dirty_paths", ()) or ()))
    if overlap:
        reasons.append("already had uncommitted changes before this run: " + ", ".join(overlap))
    if not reasons:
        result.commit = coder.auto_commit() or ""
        if not result.commit:
            # git was asked and made no commit — it said why on the tool
            # output (no identity configured, a hook that refused, nothing
            # left to commit); the run must not read as if nothing was to do
            reasons.append("git made no commit (see the git error above, if any)")
    if reasons:
        result.commit_skipped = "; ".join(reasons)
        io = getattr(coder, "io", None)
        warning = getattr(io, "tool_warning", None)
        if warning is not None:
            warning(f"Auto-commit skipped — {result.commit_skipped}. Review and commit it yourself.")


def _announce(coder, result: RunResult) -> None:
    """One line after the final text: the outcome a user must not miss —
    and what it cost (W4: usage, with unknown figures shown as unknown)."""
    io = getattr(coder, "io", None)
    output = getattr(io, "tool_output", None)
    if result.status == "succeeded" and not result.changed_files:
        if output is not None and result.usage.model_calls:
            output(format_usage(result.usage))
        return  # a plain answer needs no verdict banner
    if output is None:
        return
    line = status_line(CompletionVerdict(
        status=result.status, finish_reason=result.finish_reason,
        reason=result.reason, unmet=list(result.unmet),
    ), len(result.changed_files))
    if result.commit:
        line += f" — committed {result.commit}"
    output(line)
    output(format_usage(result.usage))


def summarize_node(state: AgentGraphState) -> dict[str, Any]:
    """Finalize: output and archive only (W2 / H06).

    Nothing is decided here — judge_node already did.  The run's structured
    result is assembled once, auto-commit is gated on it, and the
    conversation is archived.
    """
    messages = state.get("messages", [])
    final = ""
    replies = [m for m in messages if m.get("role") == "assistant"]
    # A run stopped after a round of tool calls has no answer: what the model
    # wrote next to the calls was a remark on its way.
    stopped_midway = bool(replies) and bool(replies[-1].get("tool_calls"))
    if not stopped_midway:
        final = next((without_decline_marker(m["content"]) for m in reversed(replies) if m.get("content")), "")

    coder = _get_coder(state)
    verdict = dict(state.get("completion") or {})
    status = verdict.get("status") or ""
    if status not in TERMINAL_STATUSES:
        # A run that reaches finalize is over, whatever the verdict says.
        status = "failed"
        verdict["status"] = status
        verdict.setdefault("finish_reason", "not_terminal")
        verdict.setdefault("reason", "运行结束时没有完成判定。")
    if stopped_midway:
        final = f"（运行在模型给出最终回答之前停止。{verdict.get('reason') or ''}）"
    result = _run_result(state, coder, verdict, final, status)

    if coder:
        _auto_commit_if_allowed(coder, result)
        _announce(coder, result)

        # LLM summarization of old messages (mirrors legacy summarize_if_needed)
        summarizer = getattr(coder, "summarizer", None)
        if summarizer is None:
            try:
                from ..history import ChatSummary
                summarizer = ChatSummary(models=[coder.main_model], max_tokens=4096)
                coder.summarizer = summarizer
            except Exception:
                pass
        if summarizer and summarizer.too_big(coder.done_messages):
            try:
                coder.done_messages = summarizer.summarize(coder.done_messages)
            except Exception:
                pass

        coder.done_messages.extend(coder.cur_messages)
        coder.cur_messages = []
        coder._save_session()

    return {"phase": "done", "final_response": final, "run_result": result.to_dict()}


# ---------------------------------------------------------------------------
# Routing helpers
# ---------------------------------------------------------------------------

def should_finish_for_mode(state: AgentGraphState) -> bool:
    """Mode-aware completion check.

    - sniff: finish when no tool calls and model has produced text
    - plan:  finish when no tool calls (allows prior read-only tool loops)
    - act:   never force-finish here (relies on max_loops / error state)
    """
    mode = state.get("mode", "act")
    pending = state.get("pending_tool_calls")

    if pending:
        return False

    # No pending tools — for read-only modes, one response is sufficient
    if mode in ("sniff", "plan"):
        return True

    return False


def route_after_model(state: AgentGraphState) -> str:
    """After model_node: go to tool parsing if tools present, else summarize.

    Mode-aware completion:
    - sniff/plan with no pending tools -> finish immediately (text answer is enough)
    - act with no pending tools -> finish (standard behaviour)
    - any mode with pending tools and within loop budget -> tools
    """
    pending = state.get("pending_tool_calls")
    loop = state.get("loop_count", 0)
    max_loops = state.get("max_loops", 5)

    # W4 / H10: a run a budget stopped is over — and so is one whose time ran
    # out while the model was answering: its tool calls are not executed.
    budget = _budget(state)
    if state.get("budget_stop") or (budget is not None and budget.stopped):
        return "finish"
    if budget is not None and budget.check() == "time":
        budget.stop("time", detail="the model answered after the time budget ran out", iteration=loop)
        return "finish"

    # Check coder error state
    coder = _get_coder(state)
    if coder and coder.tool_exec_state.too_many_errors:
        return "finish"

    if pending and loop <= max_loops:
        return "tools"

    if state.get("model_continues") and not pending:
        return "observe"

    # No pending tools — apply mode-specific completion rule
    if should_finish_for_mode(state):
        return "finish"

    # act mode with no tools but not forced: still finish
    # (this is the pre-existing default — act without tools = done)
    return "finish"


def route_after_permission(state: AgentGraphState) -> str:
    """After permission_node: execute if tools remain, else deny/summarize."""
    pending = state.get("pending_tool_calls")
    if pending:
        return "execute"

    return "deny"


def route_after_observe(state: AgentGraphState) -> str:
    """After observe_tool_result: loop back to model or finish.

    Mode-aware: sniff/plan finish after tool results are observed because
    they only run read-only tools and don't need further loops unless the
    model explicitly requests more.  But if there are pending observations
    that the model hasn't seen yet, we should give the model a chance.

    act mode continues looping until max_loops.
    """
    loop = state.get("loop_count", 0)
    max_loops = state.get("max_loops", 5)

    # W4 / H10: once a budget stopped the run there is nothing to continue to
    budget = _budget(state)
    if state.get("budget_stop") or (budget is not None and budget.stopped):
        return "finish"

    coder = _get_coder(state)
    if coder and coder.tool_exec_state.too_many_errors:
        return "finish"

    if max_loops > 0 and loop >= max_loops:
        return "finish"

    # sniff/plan: after observing read-only tool results, give the model
    # one more chance to produce a final answer (it may have more context now)
    mode = state.get("mode", "act")
    if mode in ("sniff", "plan"):
        # Allow one more model call so it can synthesize results,
        # but should_finish_for_mode will end it after that call
        # if no new tool calls are produced.
        return "continue"

    # act mode: standard loop
    return "continue"
