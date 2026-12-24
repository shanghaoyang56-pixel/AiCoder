"""Build the LangGraph agent workflow graph."""
from __future__ import annotations

from langgraph.graph import END, StateGraph

from .nodes import (
    execute_tool_node,
    judge_node,
    model_node,
    observe_tool_result,
    parse_tool_calls,
    permission_node,
    plan_node,
    prepare_context,
    request_plan_approval,
    route_after_judge,
    route_after_model,
    route_after_observe,
    route_after_permission,
    route_after_verify,
    route_mode,
    summarize_node,
    verify_node,
)
from .state import AgentGraphState


def build_agent_graph(checkpointer=None):
    graph = StateGraph(AgentGraphState)

    graph.add_node("prepare_context", prepare_context)
    graph.add_node("plan", plan_node)
    graph.add_node("request_plan_approval", request_plan_approval)
    graph.add_node("model", model_node)
    graph.add_node("parse_tool_calls", parse_tool_calls)
    graph.add_node("permission", permission_node)
    graph.add_node("execute_tool", execute_tool_node)
    graph.add_node("verify", verify_node)
    graph.add_node("observe_tool_result", observe_tool_result)
    graph.add_node("judge", judge_node)
    graph.add_node("summarize", summarize_node)

    graph.set_entry_point("prepare_context")

    # W5: a resumed attempt re-enters at the permission step, not at the model
    graph.add_conditional_edges(
        "prepare_context",
        route_mode,
        {
            "model": "model",
            "resume": "permission",
        },
    )

    # Plan path: plan -> approval -> END
    graph.add_edge("plan", "request_plan_approval")
    graph.add_edge("request_plan_approval", END)

    # Every way out of the tool loop goes through the completion judge
    # (W2 / H06); only its verdict reaches summarize, which just outputs
    # and archives.
    #
    #   model: tools, or judge when the model stopped / hit a limit; straight
    #          to observe when nothing can run but the model is not done
    #   permission: execute, or judge when nothing was approved
    #   verify: observe, or judge when recovery says halt
    #   observe: model, or judge when the loop budget / error limit is hit
    #   prepare_context: model — or, for an attempt that continues an
    #          interrupted task, straight to permission (W5 / H14)
    graph.add_conditional_edges(
        "model",
        route_after_model,
        {
            "tools": "parse_tool_calls",
            "observe": "observe_tool_result",
            "finish": "judge",
        },
    )

    graph.add_edge("parse_tool_calls", "permission")

    graph.add_conditional_edges(
        "permission",
        route_after_permission,
        {
            "execute": "execute_tool",
            "deny": "judge",
        },
    )

    graph.add_edge("execute_tool", "verify")

    graph.add_conditional_edges(
        "verify",
        route_after_verify,
        {
            "halt": "judge",
            "continue": "observe_tool_result",
        },
    )

    graph.add_conditional_edges(
        "observe_tool_result",
        route_after_observe,
        {
            "continue": "model",
            "finish": "judge",
        },
    )

    graph.add_conditional_edges(
        "judge",
        route_after_judge,
        {
            "running": "model",
            "finalize": "summarize",
        },
    )

    graph.add_edge("summarize", END)

    return graph.compile(checkpointer=checkpointer)
