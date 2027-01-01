"""What a run has read stays in front of the model while the window has room."""
import pytest

from aicoder.context.policies import get_context_budget_for_mode, tool_output_budget
from aicoder.harness.budget import RunBudget
from aicoder.runners.function_calling_agent_runner import _without_leaked_call
from aicoder.tests import run_harness as h

LEAK = ('<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="read_file">\n'
        '<｜｜DSML｜｜ parameter name="path" string="true">a.py</｜｜DSML｜｜ parameter>\n'
        '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>')


def test_the_budget_follows_the_window():
    assert tool_output_budget("act", 126_976) == 63_488
    for mode in ("act", "plan", "sniff"):  # a small window keeps the mode's figure
        assert tool_output_budget(mode, 4096) == get_context_budget_for_mode(mode).tool_trace_tokens


@pytest.mark.parametrize("window, whole", [(126_976, True), (16_000, False)])
def test_source_read_first_is_still_there_after_five_more_reads(tmp_path, monkeypatch, window, whole):
    for i in range(6):
        (tmp_path / f"m{i}.py").write_text(
            "".join(f"value_{i}_{n} = {n}  # {'x' * 30}\n" for n in range(200)), encoding="utf-8")
    coder = h.make_coder(tmp_path, [])
    responses = [("", [("read_file", {"path": f"m{i}.py"})]) for i in range(6)] + [("Done.", [])]
    requests = h.use_function_calling(coder, monkeypatch, responses).requests
    coder.main_model.max_input_tokens = window
    coder.main_model.token_count = lambda ms: sum(len(str(m.get("content") or "")) for m in ms) // 4

    h.run(coder, "compare the six files", expect_change=False)

    first = next(m["content"] for m in requests[-1] if m.get("role") == "tool")
    assert ("value_0_100 = " in first) is whole
    assert ("read it again" in first) is not whole
    assert "value_0_0 = " in first, "even a shortened output shows what it was"


def test_a_call_written_as_text_is_not_an_answer():
    out = _without_leaked_call("Reading on.\n\n" + LEAK, tools_offered=False)
    assert out.startswith("Reading on.") and "DSML" not in out and "没有给出最终回答" in out
    assert "没有执行" in _without_leaked_call(LEAK, tools_offered=True)


@pytest.mark.parametrize("text", [None, "", "Done.", "The reply held `<｜DSML｜ calls>` markup."])
def test_an_answer_is_left_alone(text):
    assert _without_leaked_call(text, tools_offered=True) == text


def test_a_run_that_ends_on_such_a_call_says_so(tmp_path, monkeypatch):
    coder = h.make_coder(tmp_path, [])
    h.use_function_calling(coder, monkeypatch, [(LEAK, [])])

    result = h.run(coder, "look around", expect_change=False)

    assert "DSML" not in result.final_response and "没有执行" in result.final_response


def test_a_remark_next_to_a_call_is_not_the_answer(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    coder = h.make_coder(tmp_path, [])
    call = [("read_file", {"path": "a.py"})]
    h.use_function_calling(coder, monkeypatch, [("Now the helper.", call), ("And the other.", call)])

    result = h.run(coder, "look around", expect_change=False, budget=RunBudget(max_model_calls=2))

    assert result.status == "budget_exhausted"
    assert "And the other" not in result.final_response and "之前停止" in result.final_response
    assert result.reason in result.final_response
