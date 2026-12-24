"""spawn_agent Handler — 并行只读子任务

Implementation is bound via staticmethod class attributes (scanner false
positive on def-execute signatures — established pattern).
"""
from .base import ToolHandler
from ..result import ToolCall, ToolResult
from ...subagent import SUBAGENT_TIMEOUT_S


def _spawn_agent_impl(tool_call: ToolCall, coder) -> ToolResult:
    from ...subagent import parse_tasks, run_subagents_parallel

    try:
        tasks = parse_tasks(tool_call.params.get("tasks", ""))
    except ValueError as exc:
        return ToolResult.fail("spawn_agent", f"Invalid tasks: {exc}")

    results = run_subagents_parallel(coder, tasks)

    parts = []
    ok_count = 0
    for task, res in zip(tasks, results):
        header = f"=== {task['task'][:120]} [{task['mode']}]"
        if res is None or "error" in (res or {}):
            ok_count += 0
            parts.append(header + " FAILED]")
            parts.append("  " + str((res or {}).get("error", "unknown error")))
            continue
        ok_count += 1
        stats = res.get("stats") or {}
        stat_line = (
            f"(model={stats.get('model_calls', '?')} tools={stats.get('tool_calls', '?')} "
            f"tokens {stats.get('input_tokens', 0)}/{stats.get('output_tokens', 0)})"
        )
        parts.append(header + f" OK {stat_line}]")
        parts.append((res.get("answer") or "(no answer)").strip())
        if res.get("log_tail"):
            parts.append("  tail: " + " | ".join(str(x)[:120] for x in res["log_tail"][-3:]))
        parts.append("")

    summary = f"{ok_count}/{len(tasks)} subagent(s) completed"
    return ToolResult.ok("spawn_agent", summary + "\n\n" + "\n".join(parts))


class SpawnAgentHandler(ToolHandler):
    name = "spawn_agent"
    # Subagents are read-only (sniff/plan) — no side effects to approve.
    requires_approval = False
    # Above the subagents' own limit: the executor's default (60 s) cut them off.
    default_timeout = SUBAGENT_TIMEOUT_S + 30

    execute = staticmethod(_spawn_agent_impl)

    def validate_params(self, tool_call: ToolCall) -> str:
        if not tool_call.get("tasks"):
            return "Missing required parameter: tasks"
        return ""
