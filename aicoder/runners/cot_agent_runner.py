"""CoT (Chain-of-Thought) agent runner — XML/JSON text tool-call protocol.

Design reference: docs/aicoder-agent-runner-refactor-design-v1.md §6.3
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from aicoder.exceptions import LLMError, is_retryable_llm_error
from aicoder.observability.usage import is_cut_off
from aicoder.parsers.cot_xml_tool_parser import CotXmlToolParser
from aicoder.parsers.base import ParserEvent
from aicoder.runners.base_agent_runner import BaseAgentRunner, StepResult
from aicoder.tools.result import TextBlock, ToolCall

if TYPE_CHECKING:
    from aicoder.agent_step_store import AgentStepStore
    from aicoder.coders.base_coder import Coder
    from aicoder.tools.registry import ToolRegistry


class CotAgentRunner(BaseAgentRunner):
    """CoT/ReAct style runner using text-based tool calling via XML or JSON."""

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
        self._parser = CotXmlToolParser()

    def run_step(
        self,
        messages: list[dict],
        iteration: int,
        max_iterations: int,
    ) -> StepResult:
        step = self._create_step(iteration)

        # Call LLM (same logic as graph/nodes._call_llm).  A call whose every
        # attempt failed is still usage — unknown usage, N billed requests —
        # so it is recorded before the error propagates (W4 / H10).
        try:
            response_text = self._call_llm(messages)
        except LLMError:
            self._record_model_call(iteration)
            raise
        self._record_model_call(iteration)

        # Parse output via XML parser
        parser_events = self._parser.parse(response_text, self.tool_registry)

        # Extract thought, actions, and final answer from events
        thought_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        clean_text_parts: list[str] = []
        is_final = False

        for evt in parser_events:
            if evt.kind == "thought":
                thought_parts.append(evt.text)
                clean_text_parts.append(evt.text)
            elif evt.kind == "text":
                clean_text_parts.append(evt.text)
            elif evt.kind == "action":
                tc = ToolCall(name=evt.action_name, params=evt.action_input if isinstance(evt.action_input, dict) else {})
                tool_calls.append(tc)
            elif evt.kind == "final":
                is_final = True
                clean_text_parts.append(evt.text)

        thought = "\n".join(thought_parts) if thought_parts else ""
        clean_text = "\n".join(clean_text_parts).strip()

        # W5: an operation id per call — unique within the run (the iteration
        # is part of it), so a later call with the same arguments is new
        tool_call_ids = [f"tc_{iteration}_{idx}" for idx in range(len(tool_calls))]

        if tool_calls:
            # Action found — update step with first action
            first = tool_calls[0]
            self._update_step_after_parse(
                step,
                thought=thought,
                action_name=first.name,
                action_input=dict(first.params),
                action_raw=response_text,
                tool_call_id=tool_call_ids[0],
            )
            for extra_tc, extra_id in zip(tool_calls[1:], tool_call_ids[1:]):
                self.step_store.record_tool_call(step, extra_tc.name, extra_tc.params, extra_id)
        elif is_final or not tool_calls:
            # Final answer
            final_answer = clean_text or response_text.strip()
            self._update_step_after_parse(step, thought=thought)
            self._finalize_step(step, final_answer=final_answer)

        return StepResult(
            thought=thought,
            tool_calls=tool_calls,
            tool_call_ids=tool_call_ids,
            final_answer=clean_text if (is_final or not tool_calls) else "",
            clean_text=clean_text,
            raw_response=response_text,
            step=step,
            truncated=is_cut_off(self._last_finish_reason),
        )

    _last_finish_reason: str | None = None

    def _call_llm(self, messages: list[dict]) -> str:
        """Call the LLM with retry, mirroring graph/nodes._call_llm."""
        from ..observability.usage import (
            ModelCallStats,
            estimate_usage,
            extract_cache_usage,
            extract_usage,
        )

        io = self.coder.io
        text = ""
        stats = ModelCallStats(model=self.model.name)
        usage: tuple[int, int] | None = None
        start = time.monotonic()
        for attempt in range(3):
            stats.attempts = attempt + 1
            self._last_finish_reason = None
            usage = None
            try:
                if self.coder.stream:
                    resp = self.model.send_completion(messages, stream=True)
                    chunks: list[str] = []
                    for chunk in resp:
                        # Usage comes with the last chunks, on one of its own
                        # with some providers
                        reported = extract_usage(chunk)
                        if reported is not None:
                            usage = reported
                            stats.cache_read_tokens, stats.cache_write_tokens = (
                                extract_cache_usage(chunk)
                            )
                        if chunk.choices:
                            self._last_finish_reason = (
                                getattr(chunk.choices[0], "finish_reason", None)
                                or self._last_finish_reason
                            )
                        if chunk.choices and chunk.choices[0].delta:
                            delta = chunk.choices[0].delta
                            c = getattr(delta, "content", None)
                            if c:
                                chunks.append(c)
                                io.print_streaming(c)
                            reasoning = getattr(delta, "reasoning_content", None)
                            if reasoning:
                                io.print_streaming(reasoning)
                    text = "".join(chunks)
                else:
                    text = self.model.simple_send(messages) or ""
                    if text:
                        io.print_assistant_output(text)
                break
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
        stats.duration_ms = int((time.monotonic() - start) * 1000)
        if usage is not None:
            stats.input_tokens, stats.output_tokens = usage
        else:
            stats.input_tokens, stats.output_tokens = estimate_usage(messages, text)
            stats.estimated = True
        from ..observability.cost import annotate_stats_with_cost
        annotate_stats_with_cost(stats)
        self._last_model_stats = stats
        return text
