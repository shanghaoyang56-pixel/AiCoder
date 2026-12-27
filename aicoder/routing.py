"""Deterministic multi-model routing — cheap work goes to a fast model.

Routes per user turn, no LLM classifier (predictable, testable, zero added
latency). Rules, evaluated in order:

  1. mode in ``fast_modes`` (default: sniff — high-volume read-only recon
     where quality demands are lower)
  2. small context: estimated turn tokens below ``fast_threshold_tokens``
     AND no structured plan with unfinished steps (focused Q&A)

Everything else uses the main model. Disabled entirely when no fast model
is configured — zero behavior change out of the box.

Config lives in ``~/.aicoder/settings.json`` (read as raw JSON; unknown
keys ignored, independent of the pydantic Settings schema):

    "routing": {
      "enabled": true,
      "fast_model": "deepseek/deepseek-flash",
      "fast_modes": ["sniff"],
      "fast_threshold_tokens": 3000
    }
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

FAST_ROUTES = ("fast", "main")


@dataclass
class RoutingConfig:
    enabled: bool = False
    fast_model: str = ""
    fast_modes: list[str] = field(default_factory=lambda: ["sniff"])
    fast_threshold_tokens: int = 3000

    @classmethod
    def from_dict(cls, data: dict) -> "RoutingConfig":
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=bool(data.get("enabled", False)),
            fast_model=str(data.get("fast_model", "")),
            fast_modes=[str(m) for m in data.get("fast_modes", ["sniff"])],
            fast_threshold_tokens=int(data.get("fast_threshold_tokens", 3000)),
        )


def load_routing_config(settings_path: Path | None = None) -> RoutingConfig:
    path = settings_path or Path.home() / ".aicoder" / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return RoutingConfig()
    return RoutingConfig.from_dict(data.get("routing"))


_model_cache: dict[str, object] = {}


def _get_model(name: str):
    from .models import Model

    if name not in _model_cache:
        _model_cache[name] = Model(model_name=name)
    return _model_cache[name]


def estimate_turn_tokens(coder, user_input: str) -> int:
    """Cheap estimate (4 chars/token) over recent history + new input."""
    history_chars = sum(
        len(str(m.get("content", ""))) for m in coder.done_messages[-10:]
    )
    return (history_chars + len(user_input or "")) // 4


def _has_active_plan(coder) -> bool:
    steps = getattr(coder, "plan_state", None) or []
    return any(s.status in ("pending", "running", "failed") for s in steps)


def routing_decision(
    coder,
    mode: str,
    user_input: str,
    config: RoutingConfig | None = None,
) -> tuple[str, str]:
    """Return (route, reason); route is "fast" or "main"."""
    config = config or load_routing_config()
    if not config.enabled or not config.fast_model:
        return "main", "routing disabled"

    if mode in config.fast_modes:
        return "fast", f"mode '{mode}' routed to fast model"

    if _has_active_plan(coder):
        return "main", "active plan steps require the main model"

    tokens = estimate_turn_tokens(coder, user_input)
    if tokens <= config.fast_threshold_tokens:
        return "fast", f"small context (~{tokens} tokens)"

    return "main", f"large context (~{tokens} tokens)"


def route_model_for_turn(coder, mode: str, user_input: str):
    """Model instance for this turn + notices the user when routed to fast."""
    from .scripted import is_scripted

    if is_scripted(getattr(coder, "main_model", None)):
        return coder.main_model  # the script is the whole run; nothing is routed away from it
    config = load_routing_config()
    route, reason = routing_decision(coder, mode, user_input, config)
    if route == "fast":
        io = getattr(coder, "io", None)
        if io is not None:
            try:
                io.tool_output(f"[router] fast model this turn — {reason}")
            except Exception:
                pass
        return _get_model(config.fast_model)
    return coder.main_model
