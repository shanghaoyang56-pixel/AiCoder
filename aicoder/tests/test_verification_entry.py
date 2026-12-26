"""W1 / H03 — the single verification entry: argv + cwd, no shell, authorized,
deduplicated by file version.

These pin the contract ``test_harness_e2e.py`` exercises end to end:

  * a task is executed from ``argv`` in ``cwd``; a path with spaces is one
    argument and no shell ever sees the command
  * a command that cannot start is recorded with a reason
    (interpreter_missing / tool_missing / cwd_missing), not as a code failure
  * nothing runs before ``permission_service.evaluate_command`` allows it;
    the verifier gets no privilege the agent would not have, and never prompts
  * results are bound to file versions; the same version is not re-checked,
    a new version never inherits an old result
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from aicoder.approval import ApprovalController, AutoApprovalSettings
from aicoder.graph.nodes import _reusable_result, verify_node
from aicoder.graph.state import register_coder, unregister_coder
from aicoder.permission_service import evaluate_command
from aicoder.process_tree import CommandCancelled, run_tree
from aicoder.shell_policy import RiskLevel, assess, assess_argv
from aicoder.tools.result import file_digest
from aicoder.verification.planner import format_not_run_feedback, plan_verification_tasks
from aicoder.verification.runner import run_verification_tasks
from aicoder.verification.types import VerificationResult, VerificationRound, VerificationTask

PY = sys.executable
SYNTAX_ARGV = lambda *files: [PY, "-m", "py_compile", *files]   # noqa: E731


def _py_task(argv, **kw) -> VerificationTask:
    return VerificationTask(task_id="t", name="t", argv=argv, level="light", **kw)


# ---------------------------------------------------------------------------
# Runner: argv + cwd, never a shell
# ---------------------------------------------------------------------------


class TestRunnerUsesArgvWithoutShell:
    def test_argv_and_cwd_are_passed_through_unchanged(self, tmp_path):
        fake = subprocess.CompletedProcess(args=[], returncode=0, stdout="ok", stderr="")
        with patch("aicoder.verification.runner.run_tree", return_value=fake) as run:
            result = run_verification_tasks(
                [_py_task([PY, "-c", "print(1)"], cwd=str(tmp_path))], root=str(tmp_path / "elsewhere"),
            ).results[0]
        assert result.status == "passed"
        args, kwargs = run.call_args
        assert list(args[0]) == [PY, "-c", "print(1)"], "a list, never a command string"
        assert kwargs["shell"] is False
        assert Path(kwargs["cwd"]) == tmp_path
        assert kwargs["timeout"] == 120.0
        assert (tmp_path / "elsewhere" / ".aicoder" / "checks").is_dir(), "the logs go under the root given, not here"

    def test_path_with_space_is_one_argument(self, tmp_path):
        target = tmp_path / "my file.py"
        target.write_text("def x(:\n", encoding="utf-8")
        result = run_verification_tasks(
            [_py_task(SYNTAX_ARGV("my file.py"), cwd=str(tmp_path))], root=str(tmp_path),
        ).results[0]
        assert result.status == "failed" and result.exit_code == 1
        assert "my file.py" in result.output_preview, "py_compile saw one path, not two"

    def test_cwd_is_honoured(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        result = run_verification_tasks(
            [_py_task([PY, "-c", "import os; print(os.getcwd())"], cwd=str(sub))],
            root=str(tmp_path),
        ).results[0]
        assert result.status == "passed"
        assert Path(result.output_preview.strip()) == sub

    def test_result_is_bound_to_task_files_and_reports_the_process(self, tmp_path):
        target = tmp_path / "ok.py"
        target.write_text("x = 1\n", encoding="utf-8")
        digest = file_digest(str(target))
        task = _py_task(SYNTAX_ARGV("ok.py"), cwd=str(tmp_path), files={"ok.py": digest})
        result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        assert result.files == {"ok.py": digest}
        assert result.argv == task.argv and result.cwd == str(tmp_path.resolve())
        assert result.exit_code == 0 and result.ran and result.reason == ""

    def test_syntax_check_leaves_no_pycache_in_the_workspace(self, tmp_path):
        (tmp_path / "ok.py").write_text("x = 1\n", encoding="utf-8")
        run_verification_tasks([_py_task(SYNTAX_ARGV("ok.py"))], root=str(tmp_path))
        assert not (tmp_path / "__pycache__").exists()

    def test_legacy_command_string_is_tokenized_not_shelled(self, tmp_path):
        task = VerificationTask(
            task_id="legacy", name="legacy", level="light",
            command=f'"{PY}" -c "print(\'legacy ok\')"',
        )
        with patch("aicoder.verification.runner.run_tree",
                   wraps=run_tree) as run:
            result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        assert result.status == "passed"
        assert run.call_args.args[0] == [PY, "-c", "print('legacy ok')"]
        assert run.call_args.kwargs["shell"] is False

    def test_legacy_template_still_substitutes_files(self, tmp_path):
        (tmp_path / "hello.py").write_text("x = 1\n", encoding="utf-8")
        task = VerificationTask(
            task_id="syntax_check", name="Syntax", level="light",
            command=f'"{PY}" -m py_compile {{files}}',
        )
        result = run_verification_tasks([task], root=str(tmp_path), changed_files=["hello.py"]).results[0]
        assert result.status == "passed"


class TestRunnerRecordsWhyNothingRan:
    def test_missing_interpreter(self, tmp_path):
        gone = str(tmp_path / "no" / "such" / "python.exe")
        with patch("aicoder.verification.runner.run_tree") as run:
            result = run_verification_tasks([_py_task([gone, "-m", "py_compile", "x.py"])]).results[0]
        run.assert_not_called()
        assert (result.status, result.reason) == ("error", "interpreter_missing")
        assert result.exit_code is None and not result.ran

    def test_missing_tool_module_is_not_a_code_failure(self, tmp_path):
        (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
        with patch("aicoder.verification.runner.run_tree") as run:
            result = run_verification_tasks(
                [_py_task([PY, "-m", "flake8", "mod.py"], cwd=str(tmp_path))],
            ).results[0]
        run.assert_not_called(), "an uninstalled linter must not spawn a failing process"
        assert (result.status, result.reason) == ("error", "tool_missing")
        assert "flake8" in result.error_message

    def test_missing_cwd(self, tmp_path):
        result = run_verification_tasks(
            [_py_task([PY, "-c", "print(1)"], cwd=str(tmp_path / "gone"))],
        ).results[0]
        assert (result.status, result.reason) == ("error", "cwd_missing")

    def test_empty_command(self):
        result = run_verification_tasks([VerificationTask(task_id="e", name="e")]).results[0]
        assert (result.status, result.reason) == ("error", "empty_command")

    def test_timeout_is_a_reason(self, tmp_path):
        task = _py_task([PY, "-c", "import time; time.sleep(5)"], cwd=str(tmp_path), timeout_ms=300)
        result = run_verification_tasks([task]).results[0]
        assert (result.status, result.reason) == ("error", "timeout")
        assert result.exit_code is None

    def test_a_timeout_ends_what_the_check_started(self, tmp_path):
        """Maven's test JVM, pytest's children: they must not outlive the check
        (on Windows they also delayed its end)."""
        child = "import time, pathlib; time.sleep(2.5); pathlib.Path('late').touch()"
        code = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
        started = time.monotonic()
        result = run_verification_tasks([_py_task([PY, "-c", code], cwd=str(tmp_path), timeout_ms=1000)]).results[0]
        assert (result.status, result.reason) == ("error", "timeout")
        assert time.monotonic() - started < 2.4
        time.sleep(2.5)
        assert not (tmp_path / "late").exists()

    def test_a_cancel_ends_the_check_and_starts_no_other(self, tmp_path):
        child = "import time, pathlib; time.sleep(2.5); pathlib.Path('late').touch()"
        code = f"import subprocess, sys, pathlib; pathlib.Path('up').touch(); subprocess.run([sys.executable, '-c', {child!r}])"
        second = "import pathlib; pathlib.Path('second').touch()"
        tasks = [_py_task([PY, "-c", c], cwd=str(tmp_path), timeout_ms=20_000) for c in (code, second)]
        started = time.monotonic()
        with pytest.raises(CommandCancelled):
            run_verification_tasks(tasks, root=str(tmp_path), should_stop=(tmp_path / "up").exists)
        assert time.monotonic() - started < 2.4
        time.sleep(2.5)
        assert not (tmp_path / "late").exists() and not (tmp_path / "second").exists()


class TestRoundPassSemantics:
    def test_a_check_that_did_not_run_is_never_a_pass(self):
        task = VerificationTask(task_id="syntax_check", name="s", argv=SYNTAX_ARGV("a.py"))
        refused = VerificationResult.not_run(task, "not_authorized", "requires approval (safe risk)")
        assert (refused.status, refused.reason, refused.exit_code) == ("skipped", "not_authorized", None)
        assert VerificationRound(results=[refused]).all_passed is False
        assert VerificationRound(results=[refused]).to_dict()["all_passed"] is False

    def test_not_run_notice_tells_the_model_it_is_unverified(self):
        text = format_not_run_feedback({"results": [
            {"task_id": "syntax_check", "status": "skipped", "reason": "not_authorized",
             "error_message": "requires approval (safe risk)"},
        ]})
        assert "NOT verified" in text and "syntax_check" in text and "requires approval" in text
        assert format_not_run_feedback({"results": [{"task_id": "x", "status": "passed"}]}) == ""

    def test_result_dict_roundtrip_keeps_version_fields(self):
        task = VerificationTask(task_id="t", name="t", argv=SYNTAX_ARGV("a.py"), files={"a.py": "v1"})
        r = VerificationResult.not_run(task, "timeout", "Timeout after 1ms")
        again = VerificationResult.from_dict(r.to_dict())
        assert (again.reason, again.files, again.argv, again.required) == ("timeout", {"a.py": "v1"}, task.argv, True)


# ---------------------------------------------------------------------------
# Planner: concrete argv, bound to file versions
# ---------------------------------------------------------------------------


class TestPlannerEmitsArgv:
    def test_syntax_task_uses_the_current_interpreter(self, tmp_path):
        [syntax, lint] = plan_verification_tasks(["bad.py"], root=str(tmp_path), mode="act")
        assert syntax.task_id == "syntax_check" and syntax.required
        assert syntax.argv == SYNTAX_ARGV("bad.py")
        assert syntax.cwd == str(tmp_path)
        assert syntax.command == "python -m py_compile {files}", "readable template kept"

    def test_tasks_are_bound_to_file_versions(self, tmp_path):
        versions = {"b/config.py": "sha-b"}
        tasks = plan_verification_tasks(
            ["b/config.py"], root=str(tmp_path), mode="act", file_versions=versions,
        )
        assert {t.task_id for t in tasks} >= {"syntax_check", "lint"}
        assert all(t.files == versions for t in tasks)

    def test_space_in_path_stays_one_argument(self, tmp_path):
        [syntax, _lint] = plan_verification_tasks(["work space/bad.py"], root=str(tmp_path), mode="act")
        assert syntax.argv[-1] == "work space/bad.py"

    def test_same_name_in_two_directories_is_unambiguous(self, tmp_path):
        for d in ("a", "b"):
            (tmp_path / d).mkdir()
            (tmp_path / d / "config.py").write_text("VALUE = 1\n", encoding="utf-8")
        [syntax, _lint] = plan_verification_tasks(["b/config.py"], root=str(tmp_path), mode="act")
        assert "b/config.py" in syntax.argv and "a/config.py" not in syntax.argv


# ---------------------------------------------------------------------------
# Command policy + permission decision for verification commands
# ---------------------------------------------------------------------------


class TestAssessArgv:
    def test_current_interpreter_py_compile_is_safe(self, tmp_path):
        verdict = assess_argv(SYNTAX_ARGV("a.py", "dir with space/b.py"), str(tmp_path))
        assert verdict.level is RiskLevel.SAFE and not verdict.blocked

    def test_bare_python_is_not_auto_safe(self, tmp_path):
        assert assess_argv(["python", "-m", "py_compile", "a.py"], str(tmp_path)).level is RiskLevel.MEDIUM

    def test_another_interpreter_is_not_auto_safe(self, tmp_path):
        assert assess_argv([str(tmp_path / "python.exe"), "-m", "py_compile", "a.py"],
                           str(tmp_path)).level is RiskLevel.MEDIUM

    def test_file_outside_workspace_is_not_safe(self, tmp_path):
        verdict = assess_argv(SYNTAX_ARGV("../outside.py"), str(tmp_path))
        assert verdict.level is not RiskLevel.SAFE

    def test_odd_file_name_hitting_a_dangerous_pattern_is_not_safe(self, tmp_path):
        verdict = assess_argv(SYNTAX_ARGV("rm -rf ~.py"), str(tmp_path))
        assert verdict.level is RiskLevel.HIGH

    def test_pytest_is_an_ordinary_command(self, tmp_path):
        verdict = assess_argv([PY, "-m", "pytest", "test_mod.py", "-x", "-q"], str(tmp_path))
        assert verdict.level is RiskLevel.MEDIUM

    def test_shell_operators_in_a_string_command_still_need_approval(self):
        assert assess("python -m py_compile a.py; rm -rf x").level is RiskLevel.HIGH


class TestEvaluateCommand:
    def test_syntax_check_allowed_under_default_tiers(self, tmp_path):
        d = evaluate_command("act", SYNTAX_ARGV("a.py"), cwd=str(tmp_path), root=str(tmp_path))
        assert d.allowed and not d.requires_confirmation

    def test_no_controller_means_documented_defaults(self, tmp_path):
        d = evaluate_command("act", SYNTAX_ARGV("a.py"), cwd=str(tmp_path), root=str(tmp_path), approval=None)
        assert d.allowed

    def test_user_can_refuse_safe_commands(self, tmp_path):
        controller = ApprovalController(AutoApprovalSettings(execute_safe_cmds=False))
        d = evaluate_command("act", SYNTAX_ARGV("a.py"), cwd=str(tmp_path),
                             approval=controller, root=str(tmp_path))
        assert not d.allowed and d.requires_confirmation
        assert "requires approval" in d.reason

    def test_pytest_needs_the_users_command_tiers(self, tmp_path):
        argv = [PY, "-m", "pytest", "test_mod.py"]
        assert not evaluate_command("act", argv, root=str(tmp_path)).allowed
        yolo = ApprovalController(AutoApprovalSettings(yolo=True))
        assert evaluate_command("act", argv, approval=yolo, root=str(tmp_path)).allowed
        all_cmds = ApprovalController(AutoApprovalSettings(execute_all_cmds=True))
        assert evaluate_command("act", argv, approval=all_cmds, root=str(tmp_path)).allowed

    def test_path_argument_outside_workspace_is_denied_even_in_yolo(self, tmp_path):
        yolo = ApprovalController(AutoApprovalSettings(yolo=True))
        d = evaluate_command("act", SYNTAX_ARGV("../outside.py"), approval=yolo, root=str(tmp_path))
        assert not d.allowed and not d.requires_confirmation
        assert "outside workspace" in d.reason

    def test_cwd_outside_workspace_is_denied(self, tmp_path):
        d = evaluate_command("act", SYNTAX_ARGV("a.py"), cwd=str(tmp_path.parent), root=str(tmp_path))
        assert not d.allowed and "outside workspace" in d.reason

    def test_read_only_mode_only_allows_safe_commands(self, tmp_path):
        assert evaluate_command("plan", SYNTAX_ARGV("a.py"), root=str(tmp_path)).allowed
        d = evaluate_command("plan", [PY, "-m", "pytest"], root=str(tmp_path))
        assert not d.allowed and "read-only" in d.reason

    def test_blocked_pattern_is_denied_for_everyone(self, tmp_path):
        yolo = ApprovalController(AutoApprovalSettings(yolo=True))
        d = evaluate_command("act", ["rm", "-rf", "/"], approval=yolo, root=str(tmp_path))
        assert not d.allowed and not d.requires_confirmation
        assert d.risk_level is RiskLevel.CRITICAL and "SECURITY" in d.reason


# ---------------------------------------------------------------------------
# Dedup by file version
# ---------------------------------------------------------------------------


class TestDedupByFileVersion:
    def _prior(self, status, files, reason=""):
        return {"results": [{"task_id": "syntax_check", "status": status, "files": files,
                             "reason": reason, "exit_code": 0 if status == "passed" else 1}]}

    def test_same_versions_are_reused(self):
        task = VerificationTask(task_id="syntax_check", name="s", files={"a.py": "v1"})
        earlier = self._prior("failed", {"a.py": "v1"})
        assert _reusable_result(task, [earlier]) == earlier["results"][0]

    def test_new_version_never_inherits_the_old_result(self):
        task = VerificationTask(task_id="syntax_check", name="s", files={"a.py": "v2"})
        assert _reusable_result(task, [self._prior("failed", {"a.py": "v1"})]) is None
        assert _reusable_result(task, [self._prior("passed", {"a.py": "v1"})]) is None

    def test_another_file_with_the_same_digest_is_a_different_check(self):
        task = VerificationTask(task_id="syntax_check", name="s", files={"b/config.py": "v1"})
        assert _reusable_result(task, [self._prior("passed", {"a/config.py": "v1"})]) is None

    def test_refusal_is_remembered_for_the_same_version(self):
        task = VerificationTask(task_id="syntax_check", name="s", files={"a.py": "v1"})
        earlier = self._prior("skipped", {"a.py": "v1"}, reason="not_authorized")
        assert _reusable_result(task, [earlier]) == earlier["results"][0]

    def test_environment_errors_are_retried(self):
        task = VerificationTask(task_id="syntax_check", name="s", files={"a.py": "v1"})
        assert _reusable_result(task, [self._prior("error", {"a.py": "v1"}, reason="timeout")]) is None

    def test_results_without_versions_never_match(self):
        task = VerificationTask(task_id="syntax_check", name="s", files={"a.py": "v1"})
        assert _reusable_result(task, [{"results": [{"task_id": "syntax_check", "status": "failed"}]}]) is None
        assert _reusable_result(VerificationTask(task_id="syntax_check", name="s"), []) is None


# ---------------------------------------------------------------------------
# verify_node: refusal path, reuse path, events
# ---------------------------------------------------------------------------


def _state(tmp_path, observations, coder=None, prior=None):
    session = "verify-entry"
    if coder is not None:
        register_coder(session, coder)
    return {
        "session_id": session,
        "mode": "act",
        "root": str(tmp_path),
        "loop_count": 0,
        "tool_observations": observations,
        "verification_results": prior or [],
    }


def _write_obs(path: str, digest: str) -> dict:
    return {"tool_name": "write_file", "success": True, "files": [], "effects": [
        {"action": "created", "path": path, "before": "", "after": digest, "tool": "write_file"},
    ]}


class TestVerifyNodeRefusalAndReuse:
    def setup_method(self):
        from unittest.mock import MagicMock

        from aicoder.agent_step_store import AgentStepStore
        from aicoder.runners import register_runner
        from aicoder.runners.cot_agent_runner import CotAgentRunner

        coder = MagicMock()
        coder.root = "."
        coder._approval = ApprovalController()
        coder.working_set = None
        self.coder = coder
        register_coder("verify-entry", coder)
        self.store = AgentStepStore(session_id="verify-entry")
        register_runner("verify-entry", CotAgentRunner(
            coder=coder, session_id="verify-entry", mode="act",
            tool_registry={}, step_store=self.store,
        ))

    def teardown_method(self):
        from aicoder.runners import unregister_runner

        unregister_runner("verify-entry")
        unregister_coder("verify-entry")

    def _kinds(self):
        return [e.kind for e in self.store.event_store.all_events()]

    def test_refused_command_records_reason_and_spawns_nothing(self, tmp_path):
        bad = tmp_path / "bad.py"
        bad.write_text("def x(:\n", encoding="utf-8")
        self.coder._approval = ApprovalController(AutoApprovalSettings(execute_safe_cmds=False))
        with patch("aicoder.verification.runner.run_tree") as run:
            result = verify_node(_state(tmp_path, [_write_obs("bad.py", file_digest(str(bad)))]))
        run.assert_not_called()
        [syntax] = [r for r in result["verification_results"][0]["results"] if r["task_id"] == "syntax_check"]
        assert (syntax["status"], syntax["reason"], syntax["exit_code"]) == ("skipped", "not_authorized", None)
        assert syntax["files"] == {"bad.py": file_digest(str(bad))}
        assert "NOT verified" in result["tool_observations"][-1]["error"]
        assert self._kinds().count("verification_started") == 1
        kinds = self._kinds()
        assert kinds.index("verification_started") < kinds.index("verification_result")

    def test_optional_refusal_is_recorded_but_not_told_to_the_model(self, tmp_path):
        ok = tmp_path / "ok.py"
        ok.write_text("x = 1\n", encoding="utf-8")
        result = verify_node(_state(tmp_path, [_write_obs("ok.py", file_digest(str(ok)))]))
        [syntax, lint] = result["verification_results"][-1]["results"]
        assert (syntax["status"], lint["status"], lint["reason"]) == ("passed", "skipped", "not_authorized")
        assert "tool_observations" not in result, "an optional refusal is not the model's business"
        assert any(e.kind == "verification_suppressed" and e.payload["task_id"] == "lint"
                   for e in self.store.event_store.all_events())

    def test_same_version_is_reused_without_a_new_process(self, tmp_path):
        ok = tmp_path / "ok.py"
        ok.write_text("x = 1\n", encoding="utf-8")
        digest = file_digest(str(ok))
        prior = [{"results": [{
            "task_id": "syntax_check", "status": "failed", "exit_code": 1,
            "files": {"ok.py": digest}, "reason": "", "required": True,
        }]}]
        with patch("aicoder.verification.runner.run_tree") as run:
            result = verify_node(_state(tmp_path, [_write_obs("ok.py", digest)], prior=prior))
        run.assert_not_called()
        [syntax] = [r for r in result["verification_results"][-1]["results"] if r["task_id"] == "syntax_check"]
        assert syntax["reused"] is True and syntax["status"] == "failed"
        started = [e for e in self.store.event_store.all_events() if e.kind == "verification_started"][0]
        assert started.payload["task_count"] == 0 and started.payload["reused_count"] == 1

    def test_new_version_runs_again(self, tmp_path):
        ok = tmp_path / "ok.py"
        ok.write_text("x = 1\n", encoding="utf-8")
        digest = file_digest(str(ok))
        prior = [{"results": [{
            "task_id": "syntax_check", "status": "failed", "exit_code": 1, "files": {"ok.py": "older"},
        }]}]
        result = verify_node(_state(tmp_path, [_write_obs("ok.py", digest)], prior=prior))
        [syntax] = [r for r in result["verification_results"][-1]["results"] if r["task_id"] == "syntax_check"]
        assert syntax["reused"] is False and syntax["status"] == "passed" and syntax["exit_code"] == 0
        assert syntax["files"] == {"ok.py": digest}

    def test_file_that_vanished_is_recorded_not_checked(self, tmp_path):
        with patch("aicoder.verification.runner.run_tree") as run:
            result = verify_node(_state(tmp_path, [_write_obs("gone.py", "deadbeef")]))
        run.assert_not_called()
        assert "verification_results" not in result
        suppressed = [e for e in self.store.event_store.all_events() if e.kind == "verification_suppressed"]
        assert suppressed and suppressed[0].payload["reason"] == "file_missing"

    def test_only_real_changes_trigger(self, tmp_path):
        observations = [
            {"tool_name": "find_symbol", "success": True, "files": ["a.py"]},
            {"tool_name": "write_file", "success": True, "files": [], "effects": [
                {"action": "unchanged", "path": "a.py", "before": "v", "after": "v", "tool": "write_file"},
            ]},
            {"tool_name": "run_shell", "success": True, "files": [], "effects": [
                {"action": "unknown", "path": "", "tool": "run_shell"},
            ]},
        ]
        with patch("aicoder.verification.runner.run_tree") as run:
            result = verify_node(_state(tmp_path, observations))
        run.assert_not_called()
        assert "verification_results" not in result
        assert "verification" not in self._kinds()
