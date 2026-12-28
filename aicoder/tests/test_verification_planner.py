"""Tests for verification.planner — deriving tasks from changed files."""
import subprocess

import pytest

from aicoder.verification import planner
from aicoder.verification.planner import (
    format_failure_feedback,
    plan_verification_tasks,
)


def task_ids(tasks):
    return [t.task_id for t in tasks]


def by_id(tasks):
    return {t.task_id: t for t in tasks}


class TestExtensionGating:
    def test_no_trigger_files_means_no_tasks(self, tmp_path):
        tasks = plan_verification_tasks(["docs/readme.md"], root=str(tmp_path), mode="act")
        assert tasks == []

    def test_python_change_plans_syntax_and_lint(self, tmp_path):
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        ids = task_ids(tasks)
        assert "syntax_check" in ids
        assert "lint" in ids


class TestLinterSelection:
    def test_ruff_when_configured(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'x'\n\n[tool.ruff]\nline-length = 100\n",
            encoding="utf-8",
        )
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        lint = by_id(tasks)["lint"]
        assert "ruff check" in lint.command

    @pytest.mark.parametrize("installed, tool", [
        ({"flake8", "ruff"}, "flake8"), ({"flake8"}, "flake8"), ({"ruff"}, "ruff"), (set(), "flake8"),
    ])
    def test_without_config_the_linter_that_is_installed(self, tmp_path, monkeypatch, installed, tool):
        monkeypatch.setattr(planner, "_installed", installed.__contains__)

        def argv():
            return by_id(plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act"))["lint"].argv

        assert argv()[2] == tool
        assert ("--select" in argv()) == (tool == "ruff")  # errors only: the project did not choose ruff
        (tmp_path / "ruff.toml").write_text("")
        assert argv()[2] == "ruff" and "--select" not in argv()  # its own rules

    @pytest.mark.skipif(not planner._installed("ruff"), reason="needs ruff")
    def test_ruff_finds_errors_not_style(self, tmp_path, monkeypatch):
        monkeypatch.setattr(planner, "_installed", {"ruff"}.__contains__)
        (tmp_path / "mod.py").write_text("import sys\nimport os\nprint(os.name, missing)\n")
        argv = by_id(plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act"))["lint"].argv
        ran = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True)
        assert ran.returncode == 1 and "F401" in ran.stdout and "F821" in ran.stdout and "I001" not in ran.stdout

    def test_flake8_fallback_without_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(planner, "_installed", {"flake8"}.__contains__)
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'x'\n", encoding="utf-8"
        )
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        lint = by_id(tasks)["lint"]
        assert "flake8" in lint.command

    def test_mypy_only_when_configured(self, tmp_path):
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        assert "type_check" not in task_ids(tasks)

        (tmp_path / "pyproject.toml").write_text(
            "[tool.mypy]\npython_version = '3.10'\n", encoding="utf-8"
        )
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        assert "type_check" in task_ids(tasks)
        assert not planner._project_configures_ruff(str(tmp_path))  # no [tool.ruff] section


class TestRelevantTests:
    def test_test_task_only_when_tests_resolve(self, tmp_path):
        # No matching test file -> no pytest task (never the full suite)
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        assert "test_subset" not in task_ids(tasks)

    def test_sibling_test_file_planned_at_standard_level(self, tmp_path):
        (tmp_path / "test_mod.py").write_text(
            "def test_mod():\n    assert True\n", encoding="utf-8"
        )
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="act")
        test_task = by_id(tasks)["test_subset"]
        assert "test_mod.py" in test_task.command
        assert test_task.level == "standard"

    def test_changed_test_file_counts_itself(self, tmp_path):
        tasks = plan_verification_tests_for_test_file(tmp_path)
        assert "test_subset" in tasks


def plan_verification_tests_for_test_file(tmp_path):
    (tmp_path / "test_new.py").write_text(
        "def test_new():\n    assert True\n", encoding="utf-8"
    )
    tasks = plan_verification_tasks(["test_new.py"], root=str(tmp_path), mode="act")
    return task_ids(tasks)


class TestLevelGating:
    def test_light_mode_drops_lint(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            "[tool.ruff]\nline-length = 100\n", encoding="utf-8"
        )
        tasks = plan_verification_tasks(["mod.py"], root=str(tmp_path), mode="sniff")
        ids = task_ids(tasks)
        assert "syntax_check" in ids
        assert "lint" not in ids
        assert "type_check" not in ids

    def test_blocked_tasks_excluded(self, tmp_path):
        from aicoder.verification.policy import VerificationPolicy

        policy = VerificationPolicy(blocked_tasks=frozenset({"lint"}))
        tasks = plan_verification_tasks(
            ["mod.py"], root=str(tmp_path), mode="act", policy=policy
        )
        assert "lint" not in task_ids(tasks)


class TestTypeScript:
    def test_tsc_planned_when_tsconfig_exists(self, tmp_path):
        (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
        tasks = plan_verification_tasks(["src/app.ts"], root=str(tmp_path), mode="act")
        assert "type_check" in task_ids(tasks)

    def test_ts_without_tsconfig_skips_typecheck(self, tmp_path):
        tasks = plan_verification_tasks(["src/app.ts"], root=str(tmp_path), mode="act")
        assert "type_check" not in task_ids(tasks)


class TestFormatFailureFeedback:
    def test_empty_when_all_passed(self):
        round_dict = {"results": [{"task_id": "lint", "status": "passed"}]}
        assert format_failure_feedback(round_dict) == ""

    def test_failed_task_diagnostics_included(self):
        round_dict = {
            "results": [
                {"task_id": "lint", "status": "failed", "output_preview": "E501 line too long"},
                {"task_id": "syntax_check", "status": "passed"},
            ]
        }
        text = format_failure_feedback(round_dict)
        assert "lint FAILED" in text
        assert "E501 line too long" in text
        assert "syntax_check" not in text

    def test_error_status_included(self):
        round_dict = {
            "results": [
                {"task_id": "type_check", "status": "error", "error_message": "Timeout"},
            ]
        }
        text = format_failure_feedback(round_dict)
        assert "type_check ERROR" in text
        assert "Timeout" in text

    def test_long_output_truncated(self):
        round_dict = {
            "results": [
                {"task_id": "lint", "status": "failed", "output_preview": "x" * 1000},
            ]
        }
        text = format_failure_feedback(round_dict)
        assert len(text) < 600
