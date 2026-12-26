"""What a model call costs, from the price table's figures (USD per token)."""
from types import SimpleNamespace

import pytest

from aicoder.observability.cost import annotate_stats_with_cost, estimate_cost
from aicoder.observability.usage import ModelCallStats, format_usage

PRICES = {
    "flash": {"input_cost_per_token": 3e-07, "output_cost_per_token": 1.2e-06,
              "cache_read_input_token_cost": 6e-09, "cache_creation_input_token_cost": 0.0},
    "surcharge": {"input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,
                  "cache_read_input_token_cost": 3e-07, "cache_creation_input_token_cost": 3.75e-06},
    "plain": {"input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06},
    "unpriced": {"input_cost_per_token": 0.0, "output_cost_per_token": None},
}


@pytest.fixture(autouse=True)
def prices(monkeypatch):
    import aicoder.llm

    monkeypatch.setattr(aicoder.llm, "litellm", SimpleNamespace(get_model_info=PRICES.__getitem__))


@pytest.mark.parametrize("model, tokens, usd", [
    ("plain", (1_000_000, 1_000_000), 3.0),
    ("flash", (87_947, 1_255), 0.02789),            # a real run, shown as $0.0000
    ("flash", (10_000, 0, 8_000, 2_000), 0.000648),  # the misses at the normal price
    ("surcharge", (10_000, 100, 6_000, 3_000), 0.01755),
    ("plain", (1_000, 0, 900, 0), 0.001),           # no price for cached input: the normal one
    ("plain", (100, 0, 500, 500), 0.0001),          # never more cached than sent
])
def test_cost(model, tokens, usd):
    assert estimate_cost(model, *tokens).cost_usd == pytest.approx(usd, abs=1e-6)


@pytest.mark.parametrize("model", ["unpriced", "not in the table", ""])
def test_no_price_is_unknown_not_zero(model):
    assert estimate_cost(model, 1000, 1000) is None


def test_the_figure_a_reader_sees():
    stats = ModelCallStats(model="flash", input_tokens=87_947, output_tokens=1_255)
    annotate_stats_with_cost(stats)
    line = format_usage({"model_calls": 7, "input_tokens": 87_947, "output_tokens": 1_255,
                         "token_quality": "measured", "cost_usd": stats.cost_usd})
    assert line.endswith("$0.0279")
