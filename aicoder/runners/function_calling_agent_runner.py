"""Function Calling agent runner — native structured tool_calls protocol.

Design reference: docs/aicoder-agent-runner-refactor-design-v1.md §6.4
"""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

from aicoder.exceptions import LLMError, is_retryable_llm_error
from aicoder.observability.usage import is_cut_off
from aicoder.parsers.function_call_parser import FunctionCallParser
from aicoder.runners.base_agent_runner import BaseAgentRunner, StepResult
from aicoder.tool_schema_builder import ToolSchemaBuilder
from aicoder.tools.result import ToolCall, ToolResult

if TYPE_CHECKING:
    from aicoder.agent_step_store import AgentStepStore
    from aicoder.coders.base_coder import Coder
    from aicoder.tools.registry import ToolRegistry


#: DeepSeek's own markup for a tool call, on a line of its own. The provider
#: turns it into ``tool_calls``, except where no tools were offered: then the
#: model's wish to go on arrives as text.
_LEAKED_CALL = re.compile(r"^[ \t]*<[｜|]+[ \t]*DSML[ \t]*[｜|]+[ \t]*(?:\w*calls|invoke)\b", re.MULTILINE)


def _without_leaked_call(content: str | None, tools_offered: bool) -> str | None:
    """*content* with a tool call written as text replaced by what it means."""
    found = _LEAKED_CALL.search(content or "")
    if not found:
        return content
    why = ("模型把工具调用写成了文字，调用没有执行。" if tools_offered
           else "模型调用次数已用完：模型还想继续调用工具，没有给出最终回答。")
    return f"{content[:found.start()].rstrip()}\n\n（{why}）".lstrip()


class FunctionCallingAgentRunner(BaseAgentRunner):
    """Runner using native function calling (OpenAI-compatible tool_calls)."""

    def __init__(
        self,
        coder: "Coder",
        session_id: str,
        mode: str,
        tool_registry: "ToolRegistry",
        step_store: "AgentStepStore",
        model: "object | None" = None,
    ) -> None:
        super().__init__(coder, session_id, mode, tool_registry, step_store, model=model)
        self._parser = FunctionCallParser()

    def run_step(
        self,
        messages: list[dict],
        iteration: int,
        max_iterations: int,
    ) -> StepResult:
        step = self._create_step(iteration)

        # Build tools schema
        tools = ToolSchemaBuilder.build_prompt_message_tools(self.tool_registry, self.mode)

        # Disable tools on last iteration (§14.3)
        if self._should_disable_tools(iteration, max_iterations):
            tools = None

        # Call LLM with tools.  A call whose every attempt failed is still
        # usage — unknown usage, N billed requests — so it is recorded before
        # the error propagates (W4 / H10).
        try:
            content, raw_tool_calls = self._call_llm_with_tools(messages, tools)
        except LLMError:
            self._record_model_call(iteration)
            raise
        self._record_model_call(iteration)

        truncated = is_cut_off(self._last_finish_reason)
        if not raw_tool_calls:
            content = _without_leaked_call(content, tools_offered=tools is not None)

        # Parse response
        parser_events = self._parser.parse_response(content, raw_tool_calls)

        # Extract actions
        tool_calls: list[ToolCall] = []
        tool_call_ids: list[str] = []
        failed_observations: list[ToolResult] = []
        thought = ""
        is_final = False

        # Build a name -> queued-ids mapping from raw LLM tool_calls.
        # Queue (not single value): one round may contain MULTIPLE calls to
        # the same tool — a name→id overwrite made them share one
        # tool_call_id, and providers reject duplicate ids in tool messages.
        raw_ids_by_name: dict[str, list[str]] = {}
        if raw_tool_calls:
            for idx, raw_tc in enumerate(raw_tool_calls):
                name = raw_tc.get("function", {}).get("name", f"unknown_{idx}")
                tc_id = raw_tc.get("id") or f"{step.id}_{idx}"
                raw_ids_by_name.setdefault(name, []).append(tc_id)

        def _next_id(action_name: str) -> str:
            queue = raw_ids_by_name.get(action_name)
            if queue:
                return queue.pop(0)
            return f"{step.id}_x{len(tool_calls) + len(failed_observations)}"

        for evt in parser_events:
            if evt.kind == "action" and evt.action_name:
                if isinstance(evt.action_input, dict):
                    params = evt.action_input
                    tool_calls.append(ToolCall(name=evt.action_name, params=params))
                    tool_call_ids.append(_next_id(evt.action_name))
                else:
                    if truncated:
                        params, norm_error = None, (
                            "Invalid params: the reply was cut off at the output limit in the "
                            "middle of these arguments. The call was not run. Send it again with "
                            "less content, e.g. write a large file in several smaller edits."
                        )
                    else:
                        params, norm_error = self._normalize_tool_params(
                            evt.action_input, evt.action_name,
                        )
                    # taken either way, or the next call of this tool gets this id
                    call_id = _next_id(evt.action_name)
                    if norm_error:
                        failed_observations.append(ToolResult.fail(
                            evt.action_name, norm_error,
                            meta={"error_type": "invalid_params", "tool_call_id": call_id},
                        ))
                    else:
                        tool_calls.append(ToolCall(name=evt.action_name, params=params))
                        tool_call_ids.append(call_id)
            elif evt.kind == "text":
                thought = evt.text
            elif evt.kind == "final":
                is_final = True

        clean_text = content or ""

        if tool_calls:
            first = tool_calls[0]
            # W5: every call goes on the record with its operation id — the
            # provider's — so a crash recovery can tell operations apart
            self._update_step_after_parse(
                step,
                thought=thought,
                action_name=first.name,
                action_input=dict(first.params),
                action_raw=json.dumps(raw_tool_calls) if raw_tool_calls else "",
                tool_call_id=tool_call_ids[0],
            )
            for extra_tc, extra_id in zip(tool_calls[1:], tool_call_ids[1:]):
                self.step_store.record_tool_call(step, extra_tc.name, dict(extra_tc.params), extra_id)
        elif failed_observations:
            # Not an answer: the model gets the errors back and goes on.
            self._update_step_after_parse(step, thought=thought)
        else:
            final_answer = clean_text.strip()
            self._update_step_after_parse(step, thought=thought)
            self._finalize_step(step, final_answer=final_answer)

        for failed in failed_observations:
            self.step_store.record_tool_call(step, failed.tool_name, {}, failed.meta["tool_call_id"])

        return StepResult(
            thought=thought,
            tool_calls=tool_calls,
            tool_call_ids=tool_call_ids,
            failed_observations=failed_observations,
            final_answer=clean_text if (is_final or not tool_calls) else "",
            clean_text=clean_text,
            raw_response=content or "",
            step=step,
            truncated=truncated,
        )

    def _call_llm_with_tools(
        self,
        messages: list[dict],
        tools: list[dict] | None,
    ) -> tuple[str | None, list[dict] | None]:
        """Call LLM with optional tools. Returns (content, tool_calls).

        Streams when the coder has streaming enabled: content, native
        reasoning content (e.g. DeepSeek reasoning_content), and tool-call
        deltas are accumulated across chunks; usage is taken from whichever
        chunk reports it (the final one on most providers).
        """
        from ..cache_control import apply_cache_control
        from ..observability.usage import (
            ModelCallStats,
            extract_cache_usage,
            extract_usage,
        )

        io = self.coder.io
        stats = ModelCallStats(model=self.model.name)
        start = time.monotonic()

        for attempt in range(3):
            stats.attempts = attempt + 1
            try:
                self._last_usage = None
                self._last_cache_usage = (0, 0)
                self._last_finish_reason = None
                kwargs: dict[str, Any] = {
                    "model": self.model.backend_model,
                    "messages": apply_cache_control(messages, self.model.backend_model),
                    "stream": bool(self.coder.stream),
                    "max_tokens": self.model.max_output_tokens,
                    "timeout": 60,
                }
                if tools:
                    kwargs["tools"] = tools
                if kwargs["stream"]:  # without it a stream reports no token usage at all
                    kwargs["stream_options"] = {"include_usage": True}

                if self.coder.stream:
                    content, raw_tool_calls = self._stream_completion(kwargs, io)
                else:
                    response = self._completion(kwargs)
                    self._absorb_usage(response)
                    self._last_finish_reason = getattr(response.choices[0], "finish_reason", None)
                    message = response.choices[0].message
                    content = message.content or ""
                    raw_tool_calls = None
                    if getattr(message, "reasoning_content", None):
                        io.print_streaming(message.reasoning_content)
                    if hasattr(message, "tool_calls") and message.tool_calls:
                        raw_tool_calls = [
                            {
                                "id": tc.id,
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            }
                            for tc in message.tool_calls
                        ]

                stats.duration_ms = int((time.monotonic() - start) * 1000)
                if self._last_usage:
                    stats.input_tokens, stats.output_tokens = self._last_usage
                else:
                    # Provider stream carried no usage — estimate from the
                    # request/response sizes (flagged estimated in the event)
                    from ..observability.usage import estimate_usage
                    called = "".join(
                        str(tc["function"].get("arguments") or "") for tc in raw_tool_calls or []
                    )
                    stats.input_tokens, stats.output_tokens = estimate_usage(
                        messages, (content or "") + called
                    )
                    stats.estimated = True
                stats.cache_read_tokens, stats.cache_write_tokens = self._last_cache_usage
                from ..observability.cost import annotate_stats_with_cost
                annotate_stats_with_cost(stats)
                self._last_model_stats = stats

                # Present text to IO (streaming path already printed it)
                if content and not self.coder.stream:
                    io.print_assistant_output(content)

                return content, raw_tool_calls

            except Exception as err:
                if attempt < 2 and is_retryable_llm_error(err):
                    delay = 2 ** attempt
                    io.tool_warning(
                        f"LLM error [{self.model.name}] "
                        f"(retry {attempt + 1}/3 in {delay}s): {err}"
                    )
                    time.sleep(delay)
                else:
                    stats.outcome = "error"
                    stats.duration_ms = int((time.monotonic() - start) * 1000)
                    self._last_model_stats = stats
                    raise LLMError(self.model.name, str(err))

        return "", None

    # Per-call usage scratch (reset before each attempt)
    _last_usage: tuple[int, int] | None = None
    _last_cache_usage: tuple[int, int] = (0, 0)
    _last_finish_reason: str | None = None

    def _completion(self, kwargs: dict[str, Any]) -> Any:
        """The provider call: ``litellm.completion``, unless the model answers
        requests itself — a scripted model (``aicoder/scripted.py``), whose
        ``complete`` plays back a recorded turn and never reaches a provider.

        ``litellm`` is imported here, when a request is actually made: it is
        thousands of modules, and a scripted run (the no-key regression) or
        any run that fails before the first request should not pay for them.
        """
        from aicoder.scripted import is_scripted

        if is_scripted(self.model):
            return self.model.complete(**kwargs)
        import litellm

        return litellm.completion(**kwargs)

    def _absorb_usage(self, chunk: Any) -> None:
        """Record usage fields from a response/chunk onto the scratch vars."""
        from ..observability.usage import extract_cache_usage, extract_usage

        usage = extract_usage(chunk)
        if usage is not None:
            self._last_usage = usage
            self._last_cache_usage = extract_cache_usage(chunk)

    def _stream_completion(
        self, kwargs: dict[str, Any], io: Any
    ) -> tuple[str | None, list[dict] | None]:
        """Consume a streaming completion, accumulating deltas.

        Accumulates: content deltas, reasoning_content deltas (printed as
        streaming text), and OpenAI-style tool_call fragments keyed by
        index. Usage is absorbed from whichever chunk carries it.
        """
        content_parts: list[str] = []
        tool_acc: dict[int, dict] = {}

        response = self._completion(kwargs)
        for chunk in response:
            self._absorb_usage(chunk)
            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            self._last_finish_reason = (
                getattr(choices[0], "finish_reason", None) or self._last_finish_reason
            )
            delta = getattr(choices[0], "delta", None)
            if delta is None:
                continue

            piece = getattr(delta, "content", None)
            if piece:
                content_parts.append(piece)
                io.print_streaming(piece)

            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                io.print_streaming(reasoning)

            for tc in getattr(delta, "tool_calls", None) or []:
                idx = getattr(tc, "index", None) or 0
                entry = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if getattr(tc, "id", None):
                    entry["id"] = tc.id
                fn = getattr(tc, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        entry["name"] = fn.name
                    if getattr(fn, "arguments", None):
                        entry["arguments"] += fn.arguments

        content = "".join(content_parts) or None
        raw_tool_calls = None
        if tool_acc:
            raw_tool_calls = [
                {
                    "id": entry["id"] or f"call_{idx}",
                    "function": {"name": entry["name"], "arguments": entry["arguments"]},
                }
                for idx, entry in sorted(tool_acc.items())
            ]
        return content, raw_tool_calls

    def _normalize_tool_params(
        self,
        action_input: Any,
        tool_name: str,
    ) -> tuple[dict | None, str | None]:
        """Normalize tool arguments to a dict.

        Rules:
        1. Already dict → use as-is
        2. str that opens a JSON object but does not parse → broken, an error:
           wrapped as a value it would run as a command or a path
        3. str + single required param → auto-wrap {param_name: str}
        4. str → try json.loads; if dict, use it
        5. Other types → attempt safe conversion
        6. Fail → return (None, error_message)
        """
        if isinstance(action_input, dict):
            return action_input, None

        if isinstance(action_input, str):
            if action_input.lstrip().startswith("{"):
                try:
                    json.loads(action_input)
                except (json.JSONDecodeError, ValueError):
                    return None, (
                        "Invalid params: tool arguments could not be normalized to a dict — "
                        "they are not valid JSON. The call was not run; send it again."
                    )
            spec = self.tool_registry.get(tool_name)
            if spec:
                required = spec.required_params()
                if len(required) == 1:
                    return {required[0].name: action_input}, None

            try:
                parsed = json.loads(action_input)
                if isinstance(parsed, dict):
                    return parsed, None
            except (json.JSONDecodeError, ValueError):
                pass

            return None, "Invalid params: tool arguments could not be normalized to a dict"

        # Non-dict, non-str: attempt conversion
        try:
            converted = dict(action_input)
            if isinstance(converted, dict):
                return converted, None
        except (TypeError, ValueError):
            pass

        return None, "Invalid params: tool arguments could not be normalized to a dict"
