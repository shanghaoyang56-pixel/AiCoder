"""Model usage capture — record per-call token/duration as model_call events.

Hooks sit in the agent runners (CotAgentRunner / FunctionCallingAgentRunner):
each LLM call stashes its stats on the runner, and run_step appends one
``model_call`` event per call via the step store's event store. Estimation
fallbacks (4 chars/token) are flagged ``estimated: true``.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..events.store import AgentEventStore


@dataclass
class ModelCallStats:
    """Stats for one LLM invocation (one logical call, retries included)."""

    model: str = ""
    duration_ms: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated: bool = False
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = None  # None when the model lacks a local price entry
    # W4 / H10: a retried request is a second billed request, and a call
    # whose every attempt failed has no usage at all — unknown, not zero.
    attempts: int = 1
    outcome: str = "ok"  # "ok" | "error"


def extract_usage(response: Any) -> tuple[int, int] | None:
    """Best-effort (prompt_tokens, completion_tokens) from a litellm response.

    Works for regular responses and final stream chunks that carry usage.
    Returns None when the object exposes no usage.
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    prompt = getattr(usage, "prompt_tokens", 0) or 0
    completion = getattr(usage, "completion_tokens", 0) or 0
    if prompt or completion:
        return int(prompt), int(completion)
    return None


#: What ``choices[0].finish_reason`` says when the output limit cut the reply off.
_CUT_OFF = ("length", "max_tokens")


def is_cut_off(finish_reason: Any) -> bool:
    return isinstance(finish_reason, str) and finish_reason in _CUT_OFF


def extract_cache_usage(response: Any) -> tuple[int, int]:
    """(cache_read_tokens, cache_write_tokens) from a usage object.

    Field names differ by provider:
      - Anthropic: cache_read_input_tokens / cache_creation_input_tokens
      - DeepSeek:  prompt_cache_hit_tokens / prompt_cache_miss_tokens
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0
    read = (
        getattr(usage, "cache_read_input_tokens", 0)
        or getattr(usage, "prompt_cache_hit_tokens", 0)
        or 0
    )
    write = (
        getattr(usage, "cache_creation_input_tokens", 0)
        or getattr(usage, "prompt_cache_miss_tokens", 0)
        or 0
    )
    return int(read), int(write)


def estimate_usage(messages: list[dict], output_text: str) -> tuple[int, int]:
    """Rough token estimate (4 chars per token) when the API reports no usage."""
    input_chars = sum(len(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
    return max(1, input_chars // 4), max(0, len(output_text or "") // 4)


def record_model_call(
    event_store: "AgentEventStore | None",
    *,
    iteration: int,
    stats: ModelCallStats,
) -> None:
    """Append one model_call event. Never raises — tracing must not break runs.

    W4: the event says how many requests the call took (``attempts``) and how
    it ended (``outcome``).  A call that ended in an error carries no token
    numbers — there are none to report, and a 0 would be a lie.
    """
    if event_store is None:
        return
    try:
        payload = {
            "model": stats.model,
            "duration_ms": stats.duration_ms,
            "attempts": stats.attempts,
            "outcome": stats.outcome,
            "cache_read_tokens": stats.cache_read_tokens,
            "cache_write_tokens": stats.cache_write_tokens,
        }
        if stats.outcome == "ok":
            payload["input_tokens"] = stats.input_tokens
            payload["output_tokens"] = stats.output_tokens
            payload["estimated"] = stats.estimated
        if stats.cost_usd is not None:
            payload["cost_usd"] = stats.cost_usd
        event_store.append(
            iteration=iteration,
            kind="model_call",
            payload=payload,
        )
    except Exception:
        pass


def format_usage(usage) -> str:
    """One line for a reader: calls, requests, tokens — and where the token
    figures come from.  Unknown figures are said to be unknown; a run that
    reported nothing never shows a real 0 (W4-5).

    ``usage`` is a :class:`harness.result.Usage` or its dict form.
    """
    get = usage.get if isinstance(usage, dict) else (lambda key, default=None: getattr(usage, key, default))
    calls = int(get("model_calls", 0) or 0)
    attempts = int(get("model_attempts", 0) or 0) or calls
    tools = int(get("tool_calls", 0) or 0)
    quality = get("token_quality") or "unknown"
    tokens_in = get("input_tokens")
    tokens_out = get("output_tokens")
    unknown = int(get("unknown_calls", 0) or 0)

    requests = f"{calls} model call{'s' if calls != 1 else ''}"
    if attempts != calls:
        requests += f" ({attempts} requests, {attempts - calls} retried)"
    if quality == "unknown" and tokens_in is None:
        tokens = "tokens unknown" + (f" ({unknown} request{'s' if unknown != 1 else ''} without usage data)"
                                     if unknown else "")
    else:
        sign = {"unknown": "≥", "estimated": "~"}.get(quality, "")
        tokens = f"{sign}{tokens_in} in / {sign}{tokens_out} out"
        if quality == "unknown":
            tokens += f" ({unknown} request{'s' if unknown != 1 else ''} without usage data)"
        elif quality == "estimated":
            tokens += " (estimated)"
    text = f"usage: {requests}, {tools} tool call{'s' if tools != 1 else ''}, {tokens}"
    cost = get("cost_usd")
    return text + (f", ${float(cost):.4f}" if cost is not None else "")


def timed_call_stats(model_name: str) -> tuple[ModelCallStats, Any]:
    """Create a stats object and a stop() callable that fills duration_ms."""
    stats = ModelCallStats(model=model_name)
    start = time.monotonic()

    def stop() -> ModelCallStats:
        stats.duration_ms = int((time.monotonic() - start) * 1000)
        return stats

    return stats, stop
