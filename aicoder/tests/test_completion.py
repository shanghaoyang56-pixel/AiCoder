"""W2 / H06 — the completion judge.

Two layers:

* :class:`TestDecisionTable` and friends exercise ``evaluate_completion``
  as a pure function over hand-built :class:`RunView` snapshots — the
  decision table of docs/harness-roadmap.md §W2, plus the edge cases that
  make "success" mean something.
* The ``TestW2_*`` classes run the acceptance scenarios W2-1 … W2-6 through
  the real graph / runtime (scripted model, real tools, filesystem,
  verifier and git) and read the structured :class:`RunResult`.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from aicoder.exceptions import LLMError
from aicoder.exec_io import ExecIO
from aicoder.harness.completion import (
    CHECK_APPLIES_TO,
    DECLINE_MARKER,
    CompletionPolicy,
    RunView,
    TaskSpec,
    check_applies,
    evaluate_completion,
)
from aicoder.harness.result import TERMINAL_STATUSES, RunStatus
from aicoder.process_tree import run_tree
from aicoder.runners import _run_registry, _runner_registry
from aicoder.tests import run_harness as h
from aicoder.tests.conftest import make_tool_call_xml
from aicoder.tools.result import file_digest


def view(**kw) -> RunView:
    base = dict(
        mode="act", expect_change=True, required_checks=("syntax_check",),
        changed_files={"calc.py": "v2"}, on_disk={"calc.py": "v2"},
        model_finished=True, loops_used=2, max_loops=5,
    )
    base.update(kw)
    return RunView(**base)


def check(status: str, files: dict | None = None, task_id: str = "syntax_check", **kw) -> dict:
    return {
        "task_id": task_id, "status": status, "required": task_id == "syntax_check",
        "files": files or {"calc.py": "v2"},
        "exit_code": 0 if status == "passed" else (1 if status == "failed" else None),
        "reason": "", "reused": False, "output_preview": "", "error_message": "",
        **kw,
    }


PASS = check("passed")
FAIL = check("failed", error_message="exited with code 1", output_preview="SyntaxError: invalid syntax")
REFUSED = check("skipped", reason="not_authorized")


def judge(v: RunView, **policy) -> object:
    return evaluate_completion(v, CompletionPolicy(**policy) if policy else None)


# ---------------------------------------------------------------------------
# TaskSpec
# ---------------------------------------------------------------------------


class TestTaskSpec:
    def test_act_mode_expects_a_change_unless_declared_otherwise(self):
        # W3: undeclared, the defaults are what each project kind needs; each
        # of them only speaks about its own kind's files (see check_applies).
        defaults = ("syntax_check", "type_check", "project_tests")
        assert TaskSpec(goal="fix it").resolved("act") == (True, defaults)
        assert TaskSpec(goal="fix it").resolved("plan") == (False, defaults)
        assert TaskSpec(goal="fix it", expect_change=False).resolved("act") == (False, defaults)

    def test_declared_checks_win_over_the_default(self):
        spec = TaskSpec(goal="x", required_checks=("syntax_check", "test_subset"))
        assert spec.resolved("act")[1] == ("syntax_check", "test_subset")

    def test_each_check_only_speaks_about_its_own_files(self):
        assert check_applies("syntax_check", "a/b.py")
        assert not check_applies("syntax_check", "notes.txt")
        assert check_applies("type_check", "aicoder-tui/src/App.tsx")       # was: no check at all
        assert not check_applies("type_check", "a/b.py")                   # mypy shares the id but is never required
        assert not check_applies("type_check", "notes.txt")
        assert check_applies("project_tests", "examples/order-service/src/main/java/OrderService.java")
        assert not check_applies("project_tests", "aicoder-tui/src/App.tsx")
        assert not check_applies("test_subset", "notes.txt")
        assert check_applies("custom_check", "anything")  # unknown checks cover every file
        assert set(CHECK_APPLIES_TO) == {"syntax_check", "type_check", "project_tests", "test_subset"}


# ---------------------------------------------------------------------------
# The decision table (docs/harness-roadmap.md §W2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title, view_kw, checks, status, finish_reason",
    [
        ("只读问答已回答", dict(expect_change=False, changed_files={}, on_disk={}), [],
         "succeeded", "answered"),
        ("明确要求改代码却没有有效修改（还可继续）", dict(changed_files={}, on_disk={}), [],
         "running", "continue_make_change"),
        ("明确要求改代码却没有有效修改（提醒已用完）",
         dict(changed_files={}, on_disk={}, nudges_used=1), [], "failed", "requirement_unmet"),
        ("最终版本全部必需检查通过", {}, [PASS], "succeeded", "checks_passed"),
        ("缺失验证环境", {}, [REFUSED], "unverified", "evidence_missing"),
        ("无法确定变更范围", dict(unresolved_changes=1), [PASS], "unverified", "unknown_change_scope"),
        ("必需检查失败且可修复", {}, [FAIL], "running", "continue_repair"),
        ("必需检查失败超过修复上限", dict(repair_rounds=3), [FAIL], "failed", "checks_failed"),
        ("关键操作被拒绝", dict(rejections=[{"tool_name": "write_file", "reason": "User rejected", "by": "user"}]),
         [], "blocked", "key_operation_rejected"),
        ("预算用完", dict(model_finished=False, loops_used=5), [PASS], "budget_exhausted", "loops_exhausted"),
        ("用户取消", dict(cancelled=True), [], "cancelled", "user_cancelled"),
        ("不可恢复失败", dict(error="LLM API down"), [], "failed", "runtime_error"),
    ],
)
def test_decision_table(title, view_kw, checks, status, finish_reason):
    verdict = judge(view(**view_kw, checks=checks))
    assert verdict.status == status, title
    assert verdict.finish_reason == finish_reason, title
    assert verdict.reason, "every outcome explains itself"
    assert (verdict.status == "running") == bool(verdict.nudge), title
    if verdict.status != "running":
        assert verdict.status in TERMINAL_STATUSES


@pytest.mark.parametrize("state, checks, outcome", [
    ({}, [PASS], ("succeeded", "checks_passed")),
    (dict(changed_files={}, on_disk={}, expect_change=False), [], ("succeeded", "answered")),
    (dict(changed_files={"m.go": "1"}, on_disk={"m.go": "1"}), [], ("unverified", "no_applicable_check")),
    (dict(unresolved_changes=1), [PASS], ("unverified", "unknown_change_scope")),
    (dict(changed_files={}, on_disk={}, nudges_used=9), [], ("failed", "requirement_unmet")),
])
def test_a_shell_command_git_accounts_for_is_reported_and_decides_nothing(state, checks, outcome):
    verdict = judge(view(checks=checks, unseen_commands=2, **state))
    assert (verdict.status, verdict.finish_reason) == outcome
    assert ("2 条 Shell 命令" in verdict.reason) == (verdict.status == "succeeded")


def test_an_unknown_scope_is_not_blamed_on_a_shell_command():
    """W8: an unresolved change is a shell command — or an operation the
    process was interrupted on, whose outcome could not be verified (W5).
    The reader is told how many, not that a shell command ran."""
    verdict = judge(view(unresolved_changes=2, checks=[PASS]))
    assert (verdict.status, verdict.finish_reason) == ("unverified", "unknown_change_scope")
    text = verdict.reason + "".join(verdict.unmet)
    assert "shell 命令" not in text
    assert "2 项操作" in verdict.reason and "2 项操作" in "".join(verdict.unmet)


# ---------------------------------------------------------------------------
# Success is evidence about the FINAL version
# ---------------------------------------------------------------------------


class TestEvidenceIsVersionBound:
    def test_check_passed_on_older_version_is_stale(self):
        verdict = judge(view(checks=[check("passed", files={"calc.py": "v1"})]))
        assert (verdict.status, verdict.finish_reason) == ("unverified", "evidence_stale")
        assert any("calc.py" in u for u in verdict.unmet)

    def test_file_edited_after_its_check_is_stale(self):
        verdict = judge(view(on_disk={"calc.py": "v3"}, checks=[PASS]))
        assert (verdict.status, verdict.finish_reason) == ("unverified", "evidence_stale")

    def test_latest_result_for_the_same_version_wins(self):
        verdict = judge(view(checks=[check("error", files={"calc.py": "v2"}, reason="timeout"), PASS]))
        assert verdict.status == "succeeded"

    def test_a_reused_result_is_still_evidence(self):
        verdict = judge(view(checks=[check("passed", reused=True)]))
        assert verdict.status == "succeeded"
        assert verdict.evidence[0]["reused"] is True

    def test_non_required_check_failing_does_not_block(self):
        lint_failed = check("failed", task_id="lint", error_message="E501")
        verdict = judge(view(checks=[PASS, lint_failed]))
        assert verdict.status == "succeeded"
        assert {e["task_id"] for e in verdict.evidence} == {"syntax_check"}

    def test_file_deleted_after_the_check(self):
        verdict = judge(view(on_disk={"calc.py": ""}, checks=[PASS]))
        assert verdict.status == "unverified"

    def test_a_document_needs_no_check_and_none_is_claimed(self):
        verdict = judge(view(changed_files={"notes.txt": "t1"}, on_disk={"notes.txt": "t1"}))
        assert (verdict.status, verdict.finish_reason) == ("succeeded", "documents_only")
        assert "未经检查" in verdict.reason and "notes.txt" in verdict.reason

    @pytest.mark.parametrize("path", [
        "main.go", "src/lib.rs", "deploy.yaml", "pyproject.toml", "Makefile", "requirements.txt",
        "requirements/dev.txt", "CMakeLists.txt",
    ])
    def test_a_change_no_check_speaks_about_is_unverified(self, path):
        verdict = judge(view(changed_files={path: "v1"}, on_disk={path: "v1"}))
        assert (verdict.status, verdict.finish_reason) == ("unverified", "no_applicable_check")
        assert path in verdict.reason and any(path in item for item in verdict.unmet)

    def test_checked_files_do_not_vouch_for_an_unchecked_one(self):
        both = {"calc.py": "v2", "main.go": "g1"}
        verdict = judge(view(changed_files=both, on_disk=both, checks=[PASS]))
        assert (verdict.status, verdict.finish_reason) == ("unverified", "no_applicable_check")
        assert "calc.py" not in verdict.reason

    def test_a_document_next_to_checked_code_is_named(self):
        both = {"calc.py": "v2", "docs/README.md": "d1"}
        verdict = judge(view(changed_files=both, on_disk=both, checks=[PASS]))
        assert (verdict.status, verdict.finish_reason) == ("succeeded", "checks_passed")
        assert "docs/README.md" in verdict.reason

    def test_a_declared_check_that_covers_every_file_is_evidence(self):
        go = {"main.go": "g1"}
        passed = check("passed", files=go, task_id="go_test")
        verdict = judge(view(required_checks=("go_test",), changed_files=go, on_disk=go, checks=[passed]))
        assert (verdict.status, verdict.finish_reason) == ("succeeded", "checks_passed")

    def test_evidence_lists_the_versions_it_is_about(self):
        verdict = judge(view(checks=[PASS]))
        assert verdict.evidence == [{
            "task_id": "syntax_check", "status": "passed", "required": True, "exit_code": 0,
            "reason": "", "files": {"calc.py": "v2"}, "reused": False,
        }]

    def test_missing_evidence_is_listed_next_to_its_reason(self):
        refused = judge(view(checks=[REFUSED])).evidence[0]
        assert (refused["status"], refused["reason"], refused["files"]) == (
            "skipped", "not_authorized", {"calc.py": "v2"},
        )
        assert judge(view(checks=[])).evidence[0]["status"] == "missing"
        assert judge(view(checks=[check("passed", files={"calc.py": "v1"})])).evidence[0]["status"] == "stale"


# ---------------------------------------------------------------------------
# Budget, halt, undeclared requirement
# ---------------------------------------------------------------------------


class TestBudgetAndHalting:
    def test_budget_cut_is_never_success_even_with_complete_evidence(self):
        verdict = judge(view(model_finished=False, loops_used=5, checks=[PASS]))
        assert (verdict.status, verdict.finish_reason) == ("budget_exhausted", "loops_exhausted")
        assert verdict.unmet == []  # …but the result still says the evidence is complete

    def test_finishing_on_the_last_loop_is_not_a_budget_cut(self):
        verdict = judge(view(model_finished=True, loops_used=5, checks=[PASS]))
        assert verdict.status == "succeeded"

    def test_budget_cut_lists_what_is_unmet(self):
        verdict = judge(view(model_finished=False, loops_used=5, changed_files={}, on_disk={}))
        assert verdict.status == "budget_exhausted"
        assert any("没有任何有效变更" in u for u in verdict.unmet)

    def test_halted_run_gets_no_second_chance(self):
        verdict = judge(view(halted=True, checks=[FAIL]))
        assert (verdict.status, verdict.finish_reason) == ("failed", "checks_failed")

    def test_tool_error_limit(self):
        verdict = judge(view(tool_error_limit=True, model_finished=False, checks=[PASS]))
        assert (verdict.status, verdict.finish_reason) == ("failed", "tool_error_limit")

    def test_cancellation_outranks_everything(self):
        verdict = judge(view(cancelled=True, error="boom", tool_error_limit=True, checks=[FAIL]))
        assert (verdict.status, verdict.finish_reason) == ("cancelled", "user_cancelled")

    def test_policy_limits_are_configurable(self):
        # W3: repairs have their own budget; max_nudges gates only the
        # "you have changed nothing" reminder.
        assert judge(view(checks=[FAIL], repair_rounds=1), max_repair_rounds=0).status == "failed"
        assert judge(view(checks=[FAIL], repair_rounds=2), max_repair_rounds=1).status == "failed"
        assert judge(view(checks=[FAIL]), max_nudges=0).status == "running"
        assert judge(view(changed_files={}, on_disk={}), max_nudges=2).status == "running"
        assert judge(view(changed_files={}, on_disk={}), max_nudges=0).status == "failed"


class TestRequirementScope:
    def test_undeclared_requirement_trusts_a_text_only_answer(self):
        verdict = judge(view(expect_change=None, changed_files={}, on_disk={}))
        assert (verdict.status, verdict.finish_reason) == ("succeeded", "answered")

    def test_declared_no_change_with_a_verified_change_is_still_succeeded(self):
        verdict = judge(view(expect_change=False, checks=[PASS]))
        assert verdict.status == "succeeded"

    def test_policy_denial_is_blocked(self):
        denial = {"tool_name": "edit_file", "reason": "PLAN MODE is read-only", "by": "policy"}
        verdict = judge(view(changed_files={}, on_disk={}, model_finished=False, rejections=[denial]))
        assert (verdict.status, verdict.finish_reason) == ("blocked", "denied_by_policy")

    def test_rejection_does_not_hide_a_finished_verified_change(self):
        rejection = {"tool_name": "run_shell", "reason": "User rejected", "by": "user"}
        verdict = judge(view(checks=[PASS], rejections=[rejection]))
        assert verdict.status == "succeeded"


class TestNudges:
    def test_repair_nudge_carries_the_diagnostics(self):
        verdict = judge(view(checks=[FAIL]))
        assert "SyntaxError" in verdict.nudge and "calc.py" in verdict.nudge

    def test_no_change_nudge_asks_for_the_change(self):
        verdict = judge(view(changed_files={}, on_disk={}))
        assert "no file has been changed" in verdict.nudge

    def test_to_dict_roundtrips_through_json(self):
        verdict = judge(view(checks=[PASS]))
        again = json.loads(json.dumps(verdict.to_dict(), ensure_ascii=False))
        assert again["status"] == "succeeded" and again["evidence"][0]["files"] == {"calc.py": "v2"}


@pytest.mark.parametrize("status", TERMINAL_STATUSES)
def test_every_terminal_status_is_produced_by_the_table(status):
    """The judge can produce each terminal status of the W2 vocabulary."""
    produced = {
        judge(view(**kw, checks=checks)).status
        for kw, checks in [
            (dict(expect_change=False, changed_files={}, on_disk={}), []),
            (dict(changed_files={}, on_disk={}, nudges_used=1), []),
            (dict(), [PASS]),
            (dict(), [REFUSED]),
            (dict(unresolved_changes=1), [PASS]),
            (dict(repair_rounds=3), [FAIL]),
            (dict(rejections=[{"tool_name": "x", "by": "user"}]), []),
            (dict(model_finished=False, loops_used=5), [PASS]),
            (dict(cancelled=True), []),
            (dict(error="x"), []),
        ]
    }
    assert status in produced
    assert produced <= set(TERMINAL_STATUSES) | {"running"}


# ---------------------------------------------------------------------------
# Acceptance scenarios W2-1 … W2-6 — real runtime, scripted model
# ---------------------------------------------------------------------------

FIX_CALC = h.edit("calc.py", "return a + (", "return a + b")


def digest(path) -> str:
    return file_digest(str(path))


def counting_py_compile():
    """Patch target: records every verification subprocess, runs it for real."""
    return patch("aicoder.verification.runner.run_tree", wraps=run_tree)


def py_compile_calls(spy) -> int:
    return sum(1 for call in spy.call_args_list if "py_compile" in call.args[0])


def one_terminal(tmp_path, status: str) -> dict:
    finished = h.finished(tmp_path)
    assert len(finished) == 1, f"exactly one terminal event, got {len(finished)}"
    payload = finished[0]["payload"]
    assert payload["status"] == status
    assert payload["reason"], "every outcome explains itself"
    return payload


class TestW2_1_EditSurvivesLaterModelCalls:
    SCRIPT = ["Fix.\n" + FIX_CALC, "Look.\n" + h.read("calc.py"), "Done."]

    def test_edit_is_recorded_and_the_final_version_is_what_counts(self, tmp_path):
        (tmp_path / "calc.py").write_text(h.BROKEN, encoding="utf-8")
        coder = h.make_coder(tmp_path, self.SCRIPT, confirm=[True])

        result = h.run(coder, "fix calc.py")

        final = digest(tmp_path / "calc.py")
        assert (result.status, result.finish_reason) == ("succeeded", "checks_passed")
        assert result.changed_files == {"calc.py": final}
        assert result.usage.model_calls == 3, "two more model calls after the edit"
        assert [(c["task_id"], c["status"], c["files"]) for c in result.checks] == [
            ("syntax_check", "passed", {"calc.py": final}),
        ]
        terminal = one_terminal(tmp_path, "succeeded")
        assert terminal["run_id"] == result.run_id and terminal["changed_files"] == {"calc.py": final}
        assert any("[run] succeeded" in line for line in coder.io.outputs), "CLI status line"

    def test_without_evidence_for_the_final_version_it_is_not_a_success(self, tmp_path):
        (tmp_path / "calc.py").write_text(h.BROKEN, encoding="utf-8")
        coder = h.make_coder(tmp_path, self.SCRIPT, confirm=[True], approval=h.NO_AUTO_CHECK)

        result = h.run(coder, "fix calc.py")

        assert (result.status, result.finish_reason) == ("unverified", "evidence_missing")
        assert result.changed_files == {"calc.py": digest(tmp_path / "calc.py")}
        assert result.checks[0]["status"] == "skipped"
        one_terminal(tmp_path, "unverified")


class TestW2_2_ClaimedDoneWithoutAnyChange:
    def test_change_requested_model_only_says_done(self, tmp_path):
        (tmp_path / "calc.py").write_text(h.GOOD, encoding="utf-8")
        coder = h.make_coder(tmp_path, ["已完成。", "已完成，无需修改。"])

        result = h.run(coder, "给 add 函数加上参数校验")

        assert result.status != "succeeded"
        assert (result.status, result.finish_reason) == ("failed", "requirement_unmet")
        assert any("没有任何有效变更" in u for u in result.unmet)
        assert "没有任何有效变更" in result.reason
        assert result.changed_files == {} and result.checks == []
        assert result.usage.model_calls == 2, "one reminder, then the run stops"
        assert result.final_response == "已完成，无需修改。"
        one_terminal(tmp_path, "failed")

    def test_declared_requirement_overrides_the_mode_default(self, tmp_path):
        coder = h.make_coder(tmp_path, ["Nothing to do here."], mode="act")
        result = h.run(coder, "just look", expect_change=False)
        assert (result.status, result.finish_reason) == ("succeeded", "answered")

    @pytest.mark.parametrize("mode", ["sniff", "plan"])
    def test_read_only_qa_ends_normally(self, tmp_path, mode):
        (tmp_path / "calc.py").write_text(h.GOOD, encoding="utf-8")
        coder = h.make_coder(tmp_path, ["It adds two numbers."], mode=mode)

        result = h.run(coder, "what does add do?")

        assert (result.status, result.finish_reason) == ("succeeded", "answered")
        assert result.usage.model_calls == 1 and result.changed_files == {}
        assert not any("[run]" in line for line in coder.io.outputs), "no banner on a plain answer"


class TestADeclineIsAnAnswerOnlyWhereSomebodySeesIt:
    """Act mode asks for a change by default (W2). With a real model a
    greeting then became a hunt for something to edit (the TUI, 2026-12-22).
    Asked to change, the model may now end its reply with DECLINE_MARKER: an
    answer where somebody is there — never where nobody is."""

    def test_judge_a_decline_ends_an_attended_run_as_answered(self):
        verdict = judge(view(changed_files={}, on_disk={}, declined_change=True, nudges_used=1))
        assert (verdict.status, verdict.finish_reason) == ("succeeded", "answered")
        assert "不需要改动" in verdict.reason and verdict.unmet == []

    def test_judge_an_unattended_run_is_not_answered_by_a_decline(self):
        verdict = judge(view(changed_files={}, on_disk={}, unattended=True, declined_change=True, nudges_used=1))
        assert (verdict.status, verdict.finish_reason) == ("failed", "requirement_unmet")

    def test_judge_the_policy_can_refuse_declines(self):
        verdict = judge(view(changed_files={}, on_disk={}, declined_change=True, nudges_used=1), accept_decline=False)
        assert (verdict.status, verdict.finish_reason) == ("failed", "requirement_unmet")

    def test_judge_a_decline_does_not_cover_other_unmet_items(self):
        refused = [{"tool_name": "write_file", "reason": "User rejected", "by": "user"}]
        verdict = judge(view(changed_files={}, on_disk={}, declined_change=True, nudges_used=1, rejections=refused))
        assert (verdict.status, verdict.finish_reason) == ("blocked", "key_operation_rejected")

    def test_the_reminder_offers_the_way_out_instead_of_ordering_a_change(self):
        nudge = judge(view(changed_files={}, on_disk={})).nudge
        assert f"single line {DECLINE_MARKER} and nothing else" in nudge
        assert "do not answer again" in nudge
        assert "make it now with write_file / edit_file" in nudge

    def test_through_the_runtime_a_marker_only_reply_leaves_the_first_answer_as_it_is(self, tmp_path):
        coder = h.make_coder(tmp_path, ["你好！有什么可以帮你的吗？", DECLINE_MARKER])
        result = h.run(coder, "你好")
        assert (result.status, result.finish_reason) == ("succeeded", "answered")
        assert result.final_response == ""
        assert result.usage.model_calls == 2 and result.changed_files == {}

    def test_through_the_runtime_a_greeting_is_answered(self, tmp_path):
        coder = h.make_coder(tmp_path, ["你好！有什么可以帮你的吗？", f"你好！我是 AiCoder。\n{DECLINE_MARKER}"])
        result = h.run(coder, "你好")
        assert (result.status, result.finish_reason) == ("succeeded", "answered")
        assert result.usage.model_calls == 2 and result.changed_files == {}
        assert result.final_response == "你好！我是 AiCoder。", "the marker was for the judge"
        one_terminal(tmp_path, "succeeded")

    def test_through_the_runtime_nobody_there_still_means_failed(self, tmp_path):
        coder = h.make_coder(tmp_path, ["你好！", DECLINE_MARKER], io=ExecIO(json_lines=False))
        result = h.run(coder, "你好")
        assert (result.status, result.finish_reason) == ("failed", "requirement_unmet")
        one_terminal(tmp_path, "failed")

    def test_the_marker_counts_only_after_the_reminder_and_as_the_last_line(self, tmp_path):
        after_something_else = h.make_coder(tmp_path, ["你好！", f"{DECLINE_MARKER}\nActually, let me look around."])
        assert h.run(after_something_else, "你好").status == "failed"
        # a marker in the first reply is not a decline: the judge had not asked yet
        first_reply_only = h.make_coder(tmp_path, [DECLINE_MARKER, "still looking"])
        assert h.run(first_reply_only, "你好").status == "failed"


# Small programs a shell command can run to rewrite calc.py behind the
# verifier's back (the escape sequences are Python source, written verbatim).
BREAKER = "open('calc.py', 'w').write('def add(:\\n')\n"
VALIDATOR = "open('calc.py', 'w').write('def add(a, b):\\n    return b + a\\n')\n"


class TestW2_3_StaleEvidenceAndMissingEnvironment:
    def _after_passed_check_a_shell_command_rewrites_the_file(self, tmp_path, script: str):
        h.init_git(tmp_path, {"calc.py": h.GOOD, "tool.py": script})
        coder = h.make_coder(
            tmp_path,
            ["Fix.\n" + h.edit("calc.py", "return a + b", "return a + b + 0"),   # check passes
             "Cleanup.\n" + make_tool_call_xml("run_shell", command="python tool.py"),
             "Done.", "done."],
            confirm=[True, True], git=True, auto_commits=True,
        )
        spy = counting_py_compile()
        with spy as run_spy:
            result = h.run(coder, "fix calc.py")
        return coder, result, py_compile_calls(run_spy)

    def test_file_changed_after_its_check_is_verified_again(self, tmp_path):
        coder, result, checks = self._after_passed_check_a_shell_command_rewrites_the_file(tmp_path, BREAKER)

        assert checks == 2, "once after the edit, once more for the rewritten file"
        assert (result.status, result.finish_reason) == ("failed", "checks_failed")
        final = digest(tmp_path / "calc.py")
        # The evidence about the final version is the FAILED one, not the earlier pass.
        [check] = result.checks
        assert {k: check[k] for k in ("task_id", "status", "required", "exit_code", "reason", "files", "reused")} == {
            "task_id": "syntax_check", "status": "failed", "required": True, "exit_code": 1,
            "reason": "", "files": {"calc.py": final}, "reused": False,
        }
        # W3: a failed check also says WHAT failed — the syntax error in calc.py
        assert check["failures"][0]["test"] == "calc.py" and check["preexisting"] == []
        assert (result.unresolved_changes, result.unseen_commands) == (0, 1)
        assert result.commit == "" and "status is failed" in result.commit_skipped
        one_terminal(tmp_path, "failed")

    def test_verified_rewrite_by_shell_succeeds_and_is_committed(self, tmp_path):
        coder, result, checks = self._after_passed_check_a_shell_command_rewrites_the_file(tmp_path, VALIDATOR)

        assert checks == 2
        assert (result.status, result.finish_reason) == ("succeeded", "checks_passed")
        assert "未核实" in result.reason
        assert result.checks[0]["status"] == "passed" and result.checks[0]["files"] == {
            "calc.py": digest(tmp_path / "calc.py"),
        }
        assert result.commit and result.commit_skipped == ""
        one_terminal(tmp_path, "succeeded")

    def test_check_environment_removed(self, tmp_path):
        h.init_git(tmp_path, {"calc.py": h.GOOD})
        coder = h.make_coder(
            tmp_path, ["Fix.\n" + h.edit("calc.py", "return a + b", "return a + b + 0"), "Done."],
            confirm=[True], git=True, auto_commits=True,
        )
        gone = str(tmp_path / "gone" / "python.exe")
        with patch.object(sys, "executable", gone):
            result = h.run(coder, "fix calc.py")

        assert (result.status, result.finish_reason) == ("unverified", "evidence_missing")
        assert result.checks[0]["reason"] == "interpreter_missing"
        assert any("calc.py" in u for u in result.unmet)
        assert result.commit == "", result.commit_skipped
        one_terminal(tmp_path, "unverified")

    def test_a_broken_rewrite_is_not_committed(self, tmp_path):
        self._after_passed_check_a_shell_command_rewrites_the_file(tmp_path, BREAKER)
        first_commit = h.git(tmp_path, "log", "--format=%H", "--reverse").splitlines()[0]
        assert h.head(tmp_path) == first_commit


class TestW2_4_EveryEndingHasAStatusAndExactlyOneTerminalEvent:
    def test_rejected_key_operation(self, tmp_path):
        coder = h.make_coder(tmp_path, ["Writing.\n" + h.write("calc.py", "x = 1\n"), "Fine."],
                             confirm=[False])

        result = h.run(coder, "write calc.py")

        assert (result.status, result.finish_reason) == ("blocked", "key_operation_rejected")
        assert result.rejected == [{
            "tool_name": "write_file", "reason": "User rejected the tool call.", "by": "user",
        }]
        assert "write_file" in result.reason
        assert not (tmp_path / "calc.py").exists()
        one_terminal(tmp_path, "blocked")

    def test_budget_exhausted(self, tmp_path):
        """The loop cap as a setting (W4 made it one; the fixed five rounds
        this case was written against are gone)."""
        from aicoder.harness.budget import RunBudget

        for i in range(6):
            (tmp_path / f"f{i}.txt").write_text("x", encoding="utf-8")
        coder = h.make_coder(tmp_path, [f"Reading {i}.\n" + h.read(f"f{i}.txt") for i in range(6)])

        result = h.run(coder, "read everything", budget=RunBudget(max_model_calls=5))

        assert (result.status, result.finish_reason) == ("budget_exhausted", "loops_exhausted")
        assert "预算" in result.reason and "5/5" in result.reason
        assert result.usage.model_calls == 5
        assert result.unmet, "the model never said it was done"
        one_terminal(tmp_path, "budget_exhausted")

    def test_cancelled(self, tmp_path):
        from aicoder.tests.conftest import FakeIO

        class CancelOnApproval(FakeIO):
            def request_structured_approval(self, kind, desc, preview):
                self.cancel_requested = True
                return True

        coder = h.make_coder(tmp_path, ["Writing.\n" + h.write("calc.py", "x = 1\n"), "Done."],
                             io=CancelOnApproval())

        result = h.run(coder, "write calc.py")

        assert (result.status, result.finish_reason) == ("cancelled", "user_cancelled")
        assert not (tmp_path / "calc.py").exists()
        one_terminal(tmp_path, "cancelled")

    def test_unrecoverable_check_failure(self, tmp_path):
        (tmp_path / "calc.py").write_text(h.GOOD, encoding="utf-8")
        coder = h.make_coder(
            tmp_path,
            ["One.\n" + h.edit("calc.py", "return a + b", "return a + ("),        # fails
             "Two.\n" + h.edit("calc.py", "return a + (", "return a + (("),      # fails
             "Three.\n" + h.edit("calc.py", "return a + ((", "return a + ((("),  # fails
             "Done."],
            confirm=[True, True, True],
        )

        result = h.run(coder, "break it three times")

        assert (result.status, result.finish_reason) == ("failed", "checks_failed")
        assert "修复上限" in result.reason
        assert result.checks[0]["status"] == "failed"
        assert result.usage.model_calls == 4, "no further reminder past the repair limit"
        one_terminal(tmp_path, "failed")

    def test_unrecoverable_model_failure(self, tmp_path):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        model = MagicMock()
        model.name = "bad-model"
        model.capabilities = SimpleNamespace(supports_tools=False, supports_streaming=True)
        model.max_input_tokens = 128000
        model.token_count = lambda messages: 0
        model.send_completion = MagicMock(side_effect=LLMError("bad-model", "API down"))
        coder = h.make_coder(tmp_path, [])
        coder.main_model = model

        result = h.run(coder, "anything")

        assert (result.status, result.finish_reason) == ("failed", "llm_error")
        assert "API down" in result.error
        one_terminal(tmp_path, "failed")


class TestW2_5_TasksDoNotLeakIntoEachOther:
    def test_same_session_fails_then_succeeds(self, tmp_path):
        coder = h.make_coder(
            tmp_path,
            ["Writing.\n" + h.write("bad.py", "def x(:\n"), "Done.", "done.",      # fails
             "Writing.\n" + h.write("good.py", "def y():\n    pass\n"), "Done."],  # succeeds
            confirm=[True, True],
        )

        first = h.run(coder, "write bad.py")
        second = h.run(coder, "write good.py")

        assert (first.status, first.finish_reason) == ("failed", "checks_failed")
        assert (second.status, second.finish_reason) == ("succeeded", "checks_passed")
        assert first.run_id != second.run_id
        assert list(second.changed_files) == ["good.py"]
        assert all(list(c["files"]) == ["good.py"] for c in second.checks)
        assert second.unmet == [] and second.rejected == []
        assert coder.touched.all() == ["good.py"]
        finished = h.finished(tmp_path)
        assert [p["payload"]["status"] for p in finished] == ["failed", "succeeded"]
        assert list(finished[1]["payload"]["changed_files"]) == ["good.py"]

    def test_rejection_in_run_1_is_not_attributed_to_run_2(self, tmp_path):
        coder = h.make_coder(
            tmp_path,
            ["Writing.\n" + h.write("a.py", "x = 1\n"), "Fine.",
             "Writing.\n" + h.write("b.py", "y = 1\n"), "Done."],
            confirm=[False, True, True],
        )
        first = h.run(coder, "write a")
        second = h.run(coder, "write b")
        assert first.status == "blocked" and len(first.rejected) == 1
        assert second.status == "succeeded" and second.rejected == []
        assert second.unmet == []

    def test_two_id_less_sessions_and_clean_registries(self, tmp_path):
        from aicoder.graph import state as graph_state
        from aicoder.recovery import checkpoint_guard as guard_module

        results = []
        for name in ("one", "two"):
            root = tmp_path / name
            root.mkdir()
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            coder = h.make_coder(
                root, ["Edit.\n" + h.edit("a.py", "x = 1", "x = 2"), "Done."],
                session=None, confirm=[True],
            )
            results.append(h.run(coder, f"edit a.py in {name}"))
        assert [r.status for r in results] == ["succeeded", "succeeded"]
        assert results[0].run_id != results[1].run_id
        assert all(r.session_id == "default" for r in results)
        registries = (graph_state._coder_registry, _runner_registry,
                      guard_module._guard_registry, _run_registry)
        # Nothing of either run is left behind (other tests may leave their
        # own session-keyed entries; those are not this run's to clean).
        assert not [k for reg in registries for k in reg if k.startswith("run-")]


class TestW2_6_UsersUncommittedWorkIsNeverCommitted:
    EDIT = "Document.\n" + h.edit("calc.py", "def add(a, b):", 'def add(a, b):\n    """Added."""')

    def test_skips_commit_when_the_file_already_had_user_changes(self, tmp_path):
        h.init_git(tmp_path, {"calc.py": h.GOOD})
        base = h.head(tmp_path)
        # The user's own uncommitted change …
        (tmp_path / "calc.py").write_text(
            h.GOOD.replace("a + b", "a + b  # my note"), encoding="utf-8",
        )
        coder = h.make_coder(tmp_path, [self.EDIT, "Done."], confirm=[True], git=True, auto_commits=True)

        result = h.run(coder, "add a docstring")

        assert result.status == "succeeded", result.reason
        assert result.commit == "" and "calc.py" in result.commit_skipped
        assert h.head(tmp_path) == base, "nothing committed"
        assert h.git(tmp_path, "status", "--short") == " M calc.py"
        text = (tmp_path / "calc.py").read_text(encoding="utf-8")
        assert "# my note" in text and '"""Added."""' in text, "both changes kept in the tree"
        assert any("Auto-commit skipped" in w for w in coder.io.warnings), "review notice"

    def test_skips_commit_for_the_users_untracked_file(self, tmp_path):
        h.init_git(tmp_path, {"calc.py": h.GOOD})
        base = h.head(tmp_path)
        (tmp_path / "new.py").write_text("x = 1\n", encoding="utf-8")  # user's new file, never added
        coder = h.make_coder(tmp_path, ["Edit.\n" + h.edit("new.py", "x = 1", "x = 2"), "Done."],
                             confirm=[True], git=True, auto_commits=True)
        result = h.run(coder, "edit new.py")
        assert result.status == "succeeded"
        assert result.commit == "" and "new.py" in result.commit_skipped
        assert h.head(tmp_path) == base
        assert [line.strip() for line in h.git(tmp_path, "status", "--short").splitlines()] == ["?? new.py"]

    def test_commits_a_clean_verified_change(self, tmp_path):
        h.init_git(tmp_path, {"calc.py": h.GOOD})
        base = h.head(tmp_path)
        coder = h.make_coder(tmp_path, [self.EDIT, "Done."], confirm=[True], git=True, auto_commits=True)

        result = h.run(coder, "add a docstring")

        assert result.status == "succeeded", result.reason
        assert result.commit and result.commit_skipped == ""
        assert h.head(tmp_path) != base and result.commit in h.head(tmp_path)
        assert h.git(tmp_path, "status", "--short") == ""
        assert '"""Added."""' in h.git(tmp_path, "show", "HEAD:calc.py")
        assert coder.touched.all() == [], "ledger cleared after the commit"
        assert any("committed" in line for line in coder.io.outputs)

    def test_a_commit_git_refuses_is_said_in_the_result(self, tmp_path):
        h.init_git(tmp_path, {"calc.py": h.GOOD})
        # a hook that refuses every commit: git says so and makes nothing
        hook = tmp_path / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho refused by the hook >&2\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        coder = h.make_coder(tmp_path, [self.EDIT, "Done."], confirm=[True], git=True, auto_commits=True)

        result = h.run(coder, "add a docstring")

        assert result.status == "succeeded", result.reason
        assert result.commit == ""
        # not passed over as if there had been nothing to commit
        assert "git made no commit" in result.commit_skipped
        assert any("Auto-commit skipped" in line for line in coder.io.warnings)
        assert h.git(tmp_path, "status", "--short").split() == ["M", "calc.py"], "the change stays in the working tree"

    def test_never_commits_a_run_that_did_not_succeed(self, tmp_path):
        h.init_git(tmp_path, {"calc.py": h.GOOD})
        base = h.head(tmp_path)
        coder = h.make_coder(
            tmp_path, ["Break.\n" + h.edit("calc.py", "return a + b", "return a + ("), "Done.", "done."],
            confirm=[True], git=True, auto_commits=True,
        )
        result = h.run(coder, "break calc.py")
        assert result.status == "failed"
        assert result.commit == "" and "status is failed" in result.commit_skipped
        assert h.head(tmp_path) == base
        assert h.git(tmp_path, "status", "--short") == " M calc.py"
