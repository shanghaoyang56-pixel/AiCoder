"""Graph state definition for the LangGraph agent workflow."""
from __future__ import annotations

from typing import Any, Literal, TypedDict


PermissionMode = Literal["sniff", "plan", "act"]
RunPhase = Literal[
    "idle",
    "preparing",
    "planning",
    "waiting_approval",
    "acting",
    "tool_running",
    "verifying",
    "judging",
    "summarizing",
    "done",
    "error",
]


class ApprovalRequest(TypedDict, total=False):
    id: str
    kind: Literal["plan", "tool", "command"]
    title: str
    body: str
    tool_name: str
    params: dict[str, Any]
    diff: str
    mode: PermissionMode


class ToolObservation(TypedDict, total=False):
    tool_name: str
    params: dict[str, Any]
    success: bool
    output: str
    error: str
    rejected: bool
    # v1.2: structured fields for condensation and observability
    tool_call_id: str
    error_type: str
    summary: str
    recommended_next: str
    files: list[str]
    iteration: int
    # W1/H02: structured single-step effects of the tool call on the
    # workspace ({action, path, before, after, tool}); empty unless the call
    # really changed something.  ``files`` above is NOT a change record — it
    # is the paths a read-only tool looked up or returned.
    effects: list[dict[str, Any]]


# Module-level coder registry — keeps Coder instances out of serializable state.
# Keyed by the RUN (run_id), never by the session: two runs of one session,
# or two sessions without an id, must never see each other's coder.
_coder_registry: dict[str, Any] = {}


def run_key(state: dict) -> str:
    """Registry key of the run that owns *state*.

    Its ``run_id`` — unique per attempt.  States built before W2 (and by
    tests that drive the graph directly) carry only a session_id; that
    still works as the key.
    """
    return str(state.get("run_id") or state.get("session_id") or "")


def coder_run_key(coder) -> str:
    """Registry key of the run *coder* is currently executing (or "")."""
    run_id = getattr(coder, "_run_id", None)
    if isinstance(run_id, str) and run_id:
        return run_id
    session_id = getattr(coder, "session_id", None)
    return session_id if isinstance(session_id, str) else ""


def register_coder(session_id: str, coder) -> None:
    _coder_registry[session_id] = coder


def get_registered_coder(session_id: str):
    return _coder_registry.get(session_id)


def unregister_coder(session_id: str) -> None:
    _coder_registry.pop(session_id, None)


class AgentGraphState(TypedDict, total=False):
    session_id: str
    user_input: str
    messages: list[dict[str, Any]]
    mode: PermissionMode
    phase: RunPhase
    root: str
    current_plan: str
    approved_plan: str
    approval_request: ApprovalRequest
    approval_response: bool
    pending_tool_calls: list[dict[str, Any]]
    tool_observations: list[ToolObservation]
    final_response: str
    error: str
    loop_count: int
    max_loops: int
    runner_type: str
    # Turn-scoped: True once the user rejects any tool approval this turn.
    # Lives in graph state (rebuilt per run_user_turn) rather than
    # ExecutionState, which model_node resets every loop iteration.
    user_rejected_tool: bool
    verification_results: list[dict[str, Any]]
    recovery_decisions: list[dict[str, Any]]
    last_recovery_route: dict[str, Any]
    # v1.7: Session Federation fields (optional — absent when no federation)
    task_thread_id: str
    federation_context: str
    federation_trace: dict[str, Any]
    # W2 / H04: run identity.  session_id names the conversation, task_id the
    # goal, run_id this attempt; registries are keyed by run_id.
    run_id: str
    task_id: str
    turn_id: str
    # W2 / H06: the task's declared requirements, captured at run start —
    # the graph never changes them.  expect_change None = nothing declared.
    expect_change: bool | None
    required_checks: list[str]
    allow_test_changes: bool
    # W2 / H06: exit facts the completion judge reads at every loop exit.
    model_finished: bool
    # The reply holds no runnable call yet is not an answer either: it was cut off,
    # or its tool arguments were broken. The model is called again.
    model_continues: bool
    nudges_used: int
    halt_requested: bool
    completion: dict[str, Any]   # CompletionVerdict.to_dict()
    rejected: list[dict[str, Any]]
    run_result: dict[str, Any]   # RunResult.to_dict(), written once by finalize
    # W3 / H09: the test result of each project BEFORE the first write of
    # this run ("task@project" -> {status, failing, ...}), and the effects of
    # the latest tool call that changed something — what a repair nudge names.
    baselines: dict[str, Any]
    last_changes: list[dict[str, Any]]
    # W4 / H10: the budget dimension that refused to go on ("model_calls",
    # "tool_calls", "time", "stalled") — set once, read by the judge.
    budget_stop: str
    # W4 / H11: the report of the last context compaction (what was kept,
    # what was shortened or dropped, and why).
    compaction: dict[str, Any]
    # W5 / H14: an attempt that continues an interrupted task.  ``resume_round``
    # routes it to the permission step with ``pending_tool_calls`` = the
    # operations still owed; ``recovery`` = {resumed_from, authorized
    # (op_id -> params digest of operations approved before the interruption),
    # brief (what the model is told)}.
    resume_round: bool
    recovery: dict[str, Any]
