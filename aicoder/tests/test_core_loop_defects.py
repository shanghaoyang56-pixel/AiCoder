"""The model protocol and the tools under conditions a scripted model never
produces: cut-off replies, broken arguments, refused requests, long files."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aicoder.agent_step_store import AgentStepStore
from aicoder.exceptions import LLMError, is_retryable_llm_error
from aicoder.graph.nodes import (
    CONTINUE_NUDGE,
    model_node,
    observe_tool_result,
    route_after_model,
    route_after_observe,
)
from aicoder.graph.state import register_coder, unregister_coder
from aicoder.runners import register_runner, unregister_runner
from aicoder.runners.cot_agent_runner import CotAgentRunner
from aicoder.runners.function_calling_agent_runner import FunctionCallingAgentRunner
from aicoder.tools.handlers.edit_file_handler import EditFileHandler
from aicoder.tools.handlers.read_file_handler import ReadFileHandler
from aicoder.tools.registry import ToolRegistry
from aicoder.tools.result import ToolCall
from aicoder.tools.tools.run_shell import RUN_SHELL_SPEC


def _chunk(content=None, calls=(), finish=None, usage=None):
    delta = SimpleNamespace(content=content, reasoning_content=None, tool_calls=[
        SimpleNamespace(index=i, id=call_id, function=SimpleNamespace(name=name, arguments=args))
        for i, (call_id, name, args) in enumerate(calls)
    ])
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage)


def _usage(prompt, completion):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)


@pytest.fixture
def fc(monkeypatch):
    """A function-calling runner whose provider plays back ``replies``."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    registry = ToolRegistry()
    registry.register(RUN_SHELL_SPEC)
    coder = MagicMock(stream=True, cur_messages=[])
    coder.main_model.max_input_tokens = 0  # no trimming
    coder.main_model.name = coder.main_model.backend_model = "test"
    coder.io.cancel_requested = False
    coder.tool_exec_state.too_many_errors = False
    runner = FunctionCallingAgentRunner(coder, "s", "act", registry, AgentStepStore("s"))
    runner.replies, runner.requests = [], []

    def completion(kwargs):
        runner.requests.append(kwargs)
        reply = runner.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return iter(reply)

    runner._completion = completion
    register_coder("run-t", coder)
    register_runner("run-t", runner)
    yield runner
    unregister_runner("run-t")
    unregister_coder("run-t")


def _drive(state):
    """model -> observe -> model ... until the model step routes elsewhere."""
    while True:
        state.update(model_node(state))
        route = route_after_model(state)
        if route != "observe":
            return route
        state.update(observe_tool_result(state))
        if route_after_observe(state) == "finish":
            return "limit"


def _state(max_loops=6):
    return {"run_id": "run-t", "mode": "act", "user_input": "do it", "loop_count": 0,
            "max_loops": max_loops, "messages": [{"role": "user", "content": "do it"}]}


class TestCutOffReply:
    def test_an_answer_is_continued_and_joined(self, fc):
        fc.replies = [[_chunk("The first half, "), _chunk(finish="length")],
                      [_chunk("the second."), _chunk(finish="stop")]]
        state = _state()
        assert _drive(state) == "finish"
        assert state["model_finished"] is True
        assert fc.requests[1]["messages"][-1]["content"] == CONTINUE_NUDGE
        assert [m["content"] for m in state["messages"]] == ["do it", "The first half, the second."]
        assert fc.coder.cur_messages == [
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": "The first half, the second."},
        ]

    def test_cut_off_twice(self, fc):
        fc.replies = [[_chunk("a", finish="length")], [_chunk("b", finish="length")],
                      [_chunk("c", finish="stop")]]
        state = _state()
        assert _drive(state) == "finish"
        assert state["messages"][-1]["content"] == "abc"
        assert len(fc.coder.cur_messages) == 2

    def test_cut_off_before_any_text(self, fc):
        fc.replies = [[_chunk(finish="length")], [_chunk("answer", finish="stop")]]
        state = _state()
        assert _drive(state) == "finish"
        assert all(m["content"] for m in fc.requests[1]["messages"])  # providers reject an empty one
        assert state["messages"][-1]["content"] == "answer"

    def test_never_finished_when_the_calls_run_out(self, fc):
        fc.replies = [[_chunk("a", finish="length")], [_chunk("b", finish="length")]]
        state = _state(max_loops=2)
        assert _drive(state) == "limit"
        assert state["model_finished"] is False

    def test_a_complete_answer_ends_at_once(self, fc):
        fc.replies = [[_chunk("done", finish="stop")]]
        state = _state()
        assert _drive(state) == "finish"
        assert len(fc.requests) == 1


class TestBrokenArguments:
    BROKEN = '{"command": "rm -r build/ca'

    @pytest.mark.parametrize("finish", ["length", "tool_calls", None])
    def test_goes_back_to_the_model_and_never_runs(self, fc, finish):
        fc.replies = [[_chunk(calls=[("c1", "run_shell", self.BROKEN)], finish=finish)],
                      [_chunk(calls=[("c2", "run_shell", '{"command": "ls"}')], finish="tool_calls")]]
        state = _state()
        assert _drive(state) == "tools"
        assert [c["params"] for c in state["pending_tool_calls"]] == [{"command": "ls"}]
        call, answer = fc.requests[1]["messages"][-2:]
        assert call["tool_calls"][0]["id"] == answer["tool_call_id"] == "c1"
        assert call["tool_calls"][0]["function"]["arguments"] == "{}"  # valid JSON for the provider
        assert "Invalid params" in answer["content"]

    def test_the_good_call_next_to_it_keeps_its_own_id(self, fc):
        fc.replies = [[_chunk(calls=[("bad", "run_shell", self.BROKEN),
                                     ("good", "run_shell", '{"command": "ls"}')])]]
        state = _state()
        assert _drive(state) == "tools"
        assert [c["tool_call_id"] for c in state["pending_tool_calls"]] == ["good"]
        assert [o["tool_call_id"] for o in state["tool_observations"]] == ["bad"]
        assert {c["id"] for c in state["messages"][-1]["tool_calls"]} == {"good", "bad"}


class _Refused(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status_code = status


class TestRetries:
    @pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 422])
    def test_a_refusal_is_not_sent_again(self, fc, status):
        fc.replies = [_Refused(status)] * 3
        with pytest.raises(LLMError):
            fc.run_step([{"role": "user", "content": "x"}], 0, 5)
        assert len(fc.requests) == 1
        assert fc._last_model_stats.attempts == 1

    @pytest.mark.parametrize("error", [_Refused(429), _Refused(408), _Refused(503), OSError("reset")])
    def test_a_passing_failure_is(self, fc, error):
        assert is_retryable_llm_error(error)
        fc.replies = [error, [_chunk("ok", finish="stop")]]
        assert fc.run_step([{"role": "user", "content": "x"}], 0, 5).clean_text == "ok"


class TestUsage:
    def test_a_stream_asks_for_it(self, fc):
        fc.replies = [[_chunk("ok"), SimpleNamespace(choices=[], usage=_usage(100, 7))]]
        fc.run_step([{"role": "user", "content": "x"}], 0, 5)
        assert fc.requests[0]["stream_options"] == {"include_usage": True}
        stats = fc._last_model_stats
        assert (stats.input_tokens, stats.output_tokens, stats.estimated) == (100, 7, False)

    def test_an_estimate_counts_the_tool_arguments(self, fc):
        fc.replies = [[_chunk(calls=[("c", "run_shell", '{"command": "echo hello world"}')])]]
        fc.run_step([{"role": "user", "content": "x"}], 0, 5)
        assert fc._last_model_stats.estimated and fc._last_model_stats.output_tokens > 0


class TestTextProtocol:
    def test_cut_off_and_usage(self, fc):
        runner = CotAgentRunner(fc.coder, "s", "act", fc.tool_registry, AgentStepStore("s"))
        fc.coder.main_model.send_completion = lambda messages, stream: iter([
            _chunk("half", finish="length"), SimpleNamespace(choices=[], usage=_usage(9, 3)),
        ])
        result = runner.run_step([{"role": "user", "content": "x"}], 0, 5)
        assert result.truncated
        assert (runner._last_model_stats.input_tokens, runner._last_model_stats.estimated) == (9, False)


class TestReadFile:
    def _read(self, handler, root, **params):
        return handler.execute(ToolCall(name="read_file", params={"path": "big.py", **params}),
                               SimpleNamespace(root=str(root)))

    def test_a_long_file_can_be_read_to_its_end(self, tmp_path):
        (tmp_path / "big.py").write_text("\n".join(f"line{i}" for i in range(2000)), encoding="utf-8")
        handler = ReadFileHandler()
        for start in (1, 501, 1001, 1501):
            result = self._read(handler, tmp_path, start_line=start)
            assert result.success, result.error
            assert "Already read" not in result.output
        assert "line1999" in result.output

    def test_a_repeat_is_noted_and_still_answered(self, tmp_path):
        (tmp_path / "big.py").write_text("content\n", encoding="utf-8")
        handler = ReadFileHandler()
        first, second, third = (self._read(handler, tmp_path) for _ in range(3))
        assert "Already read" not in first.output
        assert "Already read" in second.output and "content" in second.output
        assert third.output == second.output  # or the stall detection would see progress


class TestEditFile:
    def test_never_edits_another_file(self, tmp_path):
        a, b = tmp_path / "a.py", tmp_path / "b.py"
        a.write_text("a = 1\n", encoding="utf-8")
        b.write_text("value = 2\n", encoding="utf-8")
        coder = SimpleNamespace(
            root=str(tmp_path), fence=("```", "```"), abs_fnames={str(b)},
            get_rel_fname=lambda p: "b.py",
            io=SimpleNamespace(read_text=lambda p: open(p, encoding="utf-8").read(), write_text=None),
        )
        result = EditFileHandler().execute(ToolCall(name="edit_file", params={
            "path": "a.py", "search": "value = 2\n", "replace": "value = 9\n"}), coder)
        assert not result.success
        assert "This text is in b.py" in result.error
        assert b.read_text(encoding="utf-8") == "value = 2\n"


class TestSubagentLimit:
    def test_returns_at_the_limit_and_stops_the_rest(self, monkeypatch):
        import aicoder.subagent as subagent

        stopped = threading.Event()

        def slow(_parent, task, _mode):
            if task == "quick":
                return {"answer": "ok"}
            io = subagent.SilentIO(subagent._worker.stop)
            io.cancel_requested = False  # what a starting run does
            for _ in range(500):
                if io.cancel_requested:
                    stopped.set()
                    break
                time.sleep(0.01)
            return {"answer": "late"}

        monkeypatch.setattr(subagent, "run_subagent", slow)
        monkeypatch.setattr(subagent, "SUBAGENT_TIMEOUT_S", 0.2)
        started = time.monotonic()
        results = subagent.run_subagents_parallel(None, [
            {"task": "slow", "mode": "sniff"}, {"task": "quick", "mode": "sniff"}])
        assert time.monotonic() - started < 2
        assert results[0]["error"] == "timed out"
        assert results[1] == {"answer": "ok"}
        assert stopped.wait(2)

    def test_the_executor_waits_longer_than_the_subagents(self):
        from aicoder.subagent import SUBAGENT_TIMEOUT_S
        from aicoder.tools.executor import MAX_TOOL_TIMEOUT
        from aicoder.tools.handlers.spawn_agent_handler import SpawnAgentHandler

        assert SUBAGENT_TIMEOUT_S < SpawnAgentHandler.default_timeout <= MAX_TOOL_TIMEOUT
