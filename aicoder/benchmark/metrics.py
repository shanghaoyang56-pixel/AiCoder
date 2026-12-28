"""Metrics of a set of runs — the four figures of docs/harness-roadmap.md
§W6, computed from raw records and from nothing else (W6 / H18, W6-5).

A record is one launched slot — a line of ``records.jsonl``, a
``TaskResult.to_dict()``.  It says whether a run was started at all, how the
run ended, what the external judge said, and what was used.  Every figure
here is a function of such records only, so the summary of an experiment can
be recomputed from the records and compared with it.

    task pass rate        external judge passed / every started run
                          (environment errors are listed next to it, not
                          removed from the denominator)
    false completion      the run says ``succeeded`` and the judge disagrees /
                          runs that say ``succeeded``
    repair success        a required check failed first, the judge passed in
                          the end / runs where a required check failed first
                          (not the tasks that cannot be done: an honest
                          failure passes there, nothing is repaired)
    cost and latency      model calls, input and output tokens, median
                          wall-clock time, total cost / judge passes

A zero denominator makes a rate ``None`` — "not applicable", never 0 and
never 1.  A token figure is ``None`` when no run measured one; a cost is
``None`` when any run's cost is unknown — it is left blank, not guessed.
"""
from __future__ import annotations

import statistics
from collections import Counter
from typing import Any

#: Weakest first: one run with weaker token figures sets the quality of the sum.
_TOKEN_QUALITY = ("unknown", "estimated", "measured")


def _rate(numerator: int, denominator: int) -> dict:
    """``{"numerator", "denominator", "rate"}``; the rate is None when the
    denominator is zero (not applicable)."""
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": round(numerator / denominator, 4) if denominator else None,
    }


def _total(records: list[dict], key: str) -> int | None:
    """The sum of *key* over started runs; None when there is no run to sum
    or a run has no figure (missing data is never a real 0)."""
    values = [r.get(key) for r in records]
    if not values or any(v is None for v in values):
        return None
    return sum(values)


def summarize(records: list[dict]) -> dict:
    """The figures of one group of records (all of them, started or not)."""
    records = [dict(r) for r in records]
    started = [r for r in records if r.get("started")]
    not_run = [r for r in records if not r.get("started")]
    passed = [r for r in started if r.get("judge_pass")]
    environment_errors = [r for r in started if r.get("environment_error")]
    reported = [r for r in started if r.get("reported_success")]
    false_completions = [r for r in reported if not r.get("judge_pass")]
    failed_first = [r for r in started if r.get("first_required_check_failed") and not r.get("impossible")]
    repaired = [r for r in failed_first if r.get("judge_pass")]
    tokens_in = _total(started, "input_tokens")
    tokens_out = _total(started, "output_tokens")
    latencies = [r["latency_s"] for r in started if isinstance(r.get("latency_s"), (int, float))]
    costs = [r.get("cost_usd") for r in started]
    cost_known = bool(started) and all(c is not None for c in costs)
    cost_total = round(sum(costs), 6) if cost_known else None
    qualities = [r.get("token_quality") or "unknown" for r in started] or ["unknown"]
    return {
        "slots": len(records),
        "started": len(started),
        "not_run": len(not_run),
        "not_run_reasons": dict(Counter(r.get("not_run_reason", "") for r in not_run)),
        "complete": bool(records) and not not_run,
        "judge_passed": len(passed),
        "task_pass_rate": _rate(len(passed), len(started)),
        "environment_errors": len(environment_errors),
        "reported_successes": len(reported),
        "false_completions": len(false_completions),
        "false_completion_rate": _rate(len(false_completions), len(reported)),
        "first_check_failed": len(failed_first),
        "repaired": len(repaired),
        "repair_success_rate": _rate(len(repaired), len(failed_first)),
        "model_calls": sum(int(r.get("model_calls") or 0) for r in started),
        "tool_calls": sum(int(r.get("tool_calls") or 0) for r in started),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "token_quality": min(qualities, key=_TOKEN_QUALITY.index) if started else None,
        "latency_median_s": round(statistics.median(latencies), 2) if latencies else None,
        "cost_total_usd": cost_total,
        "cost_per_pass_usd": round(cost_total / len(passed), 6) if cost_known and passed else None,
        "cost_quality": ("known" if cost_known else "unknown") if started else None,
        "model_kind": _one_kind(started),
        "failure_classes": dict(Counter(r.get("failure_class") or "unclassified" for r in started)),
    }


def _one_kind(records: list[dict]) -> str | None:
    kinds = {r.get("model_kind") or "" for r in records}
    return kinds.pop() if len(kinds) == 1 else ("mixed" if kinds else None)


def compare(group_a: dict, group_b: dict) -> dict:
    """Group against group: each figure of the metric table side by side,
    and the difference (B − A) where both are numbers.

    A difference between two rates whose denominators are small says
    nothing on its own — ``repeats`` is listed so nobody forgets.
    """
    figures = ("task_pass_rate", "false_completion_rate", "repair_success_rate")
    out: dict[str, Any] = {"groups": {"A": group_a, "B": group_b}}
    for name in figures:
        a, b = group_a.get(name) or {}, group_b.get(name) or {}
        delta = None
        if a.get("rate") is not None and b.get("rate") is not None:
            delta = round(b["rate"] - a["rate"], 4)
        out[name] = {"A": a.get("rate"), "B": b.get("rate"), "B_minus_A": delta,
                     "A_fraction": f"{a.get('numerator')}/{a.get('denominator')}",
                     "B_fraction": f"{b.get('numerator')}/{b.get('denominator')}",
                     "applicable": a.get("rate") is not None and b.get("rate") is not None}
    for name in ("model_calls", "input_tokens", "output_tokens", "latency_median_s", "cost_total_usd",
                 "cost_per_pass_usd", "environment_errors", "judge_passed"):
        a, b = group_a.get(name), group_b.get(name)
        out[name] = {"A": a, "B": b, "B_minus_A": round(b - a, 6) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else None}
    return out


def render_summary(summary: dict, title: str = "") -> str:
    """The figures as people read them; ``n/a`` where a denominator is zero."""

    def pct(figure: dict) -> str:
        return f"{figure['rate'] * 100:.1f}% ({figure['numerator']}/{figure['denominator']})" if figure["rate"] is not None else "n/a (0 denominator)"

    def num(value, unit: str = "") -> str:
        return "unknown" if value is None else f"{value}{unit}"

    lines = [title] if title else []
    lines += [
        f"  slots            {summary['slots']}   started {summary['started']}   not run {summary['not_run']}"
        + ("" if summary["complete"] else "   (incomplete)")
        + (f"   reasons {summary['not_run_reasons']}" if summary["not_run"] else ""),
        f"  task pass rate   {pct(summary['task_pass_rate'])}   environment errors {summary['environment_errors']}",
        f"  false completion {pct(summary['false_completion_rate'])}",
        f"  repair success   {pct(summary['repair_success_rate'])}",
        f"  model calls      {summary['model_calls']}   tool calls {summary['tool_calls']}",
        f"  tokens in/out    {num(summary['input_tokens'])} / {num(summary['output_tokens'])}"
        f"   ({summary['token_quality'] or 'no run'})",
        f"  latency median   {num(summary['latency_median_s'], ' s')}",
        f"  cost             total {num(summary['cost_total_usd'], ' USD')}   "
        f"per pass {num(summary['cost_per_pass_usd'], ' USD')}   ({summary['cost_quality'] or 'no run'})",
    ]
    if summary.get("model_kind") == "scripted":
        lines.append("  SCRIPTED MODEL — a regression of the harness and the judges, never a model's result")
    return "\n".join(lines)
