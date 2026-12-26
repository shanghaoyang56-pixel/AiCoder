"""Cost accounting — per-call USD estimates from litellm's local price map.

Uses litellm's bundled model price table (the process already sets
LITELLM_LOCAL_MODEL_COST_MAP=True in main, so no network fetch). When the
model is unknown to the table, cost is omitted (None) rather than guessed.

Cost flows: model_call events carry ``cost_usd`` per call; ``aicoder trace``
and benchmark reports aggregate session totals.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CostEstimate:
    cost_usd: float
    input_rate: float  # USD per 1M input tokens
    output_rate: float
    known: bool


def estimate_cost(
    model_name: str, input_tokens: int, output_tokens: int,
    cache_read_tokens: int = 0, cache_write_tokens: int = 0,
) -> CostEstimate | None:
    """Best-effort USD cost; None when the model has no local price entry.

    ``input_tokens`` includes the cached ones (litellm reports every provider
    that way); those have a price of their own.
    """
    if not model_name:
        return None
    try:
        from aicoder.llm import litellm

        # USD per token — not per million
        info = litellm.get_model_info(model_name)
        in_rate = float(info.get("input_cost_per_token") or 0.0)
        out_rate = float(info.get("output_cost_per_token") or 0.0)
        if in_rate == 0.0 and out_rate == 0.0:
            return None
        # No price of its own (0 included: DeepSeek calls a miss a "write"): the normal one.
        read_rate = float(info.get("cache_read_input_token_cost") or 0.0) or in_rate
        write_rate = float(info.get("cache_creation_input_token_cost") or 0.0) or in_rate
        read = min(max(cache_read_tokens, 0), input_tokens)
        write = min(max(cache_write_tokens, 0), input_tokens - read)
        cost = (
            (input_tokens - read - write) * in_rate + read * read_rate + write * write_rate
            + output_tokens * out_rate
        )
        return CostEstimate(
            cost_usd=round(cost, 6),
            input_rate=in_rate * 1_000_000,
            output_rate=out_rate * 1_000_000,
            known=True,
        )
    except Exception:
        return None


def annotate_stats_with_cost(stats) -> None:
    """Fill stats.cost_usd in place when the model is in the price table."""
    est = estimate_cost(
        stats.model, stats.input_tokens, stats.output_tokens,
        stats.cache_read_tokens, stats.cache_write_tokens,
    )
    if est is not None:
        stats.cost_usd = est.cost_usd
