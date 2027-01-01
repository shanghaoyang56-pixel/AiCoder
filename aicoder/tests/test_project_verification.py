"""W3 / H07 — project boundaries; acceptance cases W3-1 and W3-2 (docs/stages/W3.md).

Two layers, as in W1 and W2:

* unit tests of ``verification/project`` (who owns a changed file) and of
  the planner / runner / permission stack built on it — hermetic: the only
  processes they start are interpreters;
* the acceptance cases themselves.  W3-1 runs the REAL ``aicoder-tui``
  typecheck and a real ``py_compile`` on this repository's layout; W3-2
  runs the read-only acceptance judge against the original order-service
  sample and against the reference solution.  Both need the real toolchains
  (Node and the TUI's node_modules; a JDK and the Maven wrapper) and run
  when ``AICODER_REAL_TOOLS=1`` is set — their output is the stage's
  evidence (docs/stages/evidence/W3/).
"""
from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from aicoder.approval import ApprovalController, AutoApprovalSettings
from aicoder.permission_service import evaluate_command
from aicoder.process_tree import run_tree
from aicoder.shell_policy import RiskLevel, assess_argv
from aicoder.tools.result import file_digest
from aicoder.verification import report
from aicoder.verification.planner import plan_verification_tasks, unplaced_changes
from aicoder.verification.policy import VerificationPolicy
from aicoder.verification.project import (
    ALL_DEFAULT_REQUIRED_CHECKS,
    DEFAULT_REQUIRED_CHECKS,
    TEST_CHECKS,
    TSC,
    find_project,
    group_changes,
    kind_of,
)
from aicoder.verification.runner import _executable_path, run_verification_tasks
from aicoder.verification.types import VerificationTask

from .w3_harness import REPO, acceptance_module, needs_real_tools

ALL_COMMANDS = ApprovalController(AutoApprovalSettings(execute_all_cmds=True))


def touch(root: Path, rel: str, content: str = "x\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def w3_workspace(tmp_path: Path) -> list[str]:
    """This repository's layout in miniature: a Python project at the root,
    a TypeScript project in aicoder-tui/, a Maven sample under examples/.
    Returns three files, one changed in each project."""
    touch(tmp_path, "pyproject.toml", "[project]\nname = 'ws'\n")
    touch(tmp_path, "aicoder/x.py", "x = 1\n")
    touch(tmp_path, "aicoder-tui/package.json", "{}\n")
    touch(tmp_path, "aicoder-tui/tsconfig.json", "{}\n")
    touch(tmp_path, f"aicoder-tui/{TSC}", "// pretend compiler\n")
    touch(tmp_path, "aicoder-tui/src/a.tsx", "export const a = 1;\n")
    touch(tmp_path, "aicoder-tui/src/b.ts", "export const b = 2;\n")
    touch(tmp_path, "examples/order-service/pom.xml", "<project/>\n")
    touch(tmp_path, "examples/order-service/src/main/java/com/example/orders/OrderService.java",
          "class OrderService {}\n")
    return ["aicoder/x.py", "aicoder-tui/src/a.tsx", "aicoder-tui/src/b.ts"]


def versions_of(root: Path, files: list[str]) -> dict[str, str]:
    return {f: file_digest(str(root / f)) or "" for f in files}


def maven_task(argv, cwd, **kw) -> VerificationTask:
    return VerificationTask(task_id="project_tests", name="t", tool="maven", argv=argv, cwd=str(cwd), **kw)


# ---------------------------------------------------------------------------
# project.py — who owns a changed file
# ---------------------------------------------------------------------------


class TestProjectBoundaries:
    def test_a_file_is_what_its_suffix_says(self):
        assert kind_of("aicoder/graph/nodes.py") == "python"
        for suffix in (".ts", ".tsx", ".js", ".jsx"):
            assert kind_of(f"aicoder-tui/src/App{suffix}") == "node"
        assert kind_of("examples/order-service/src/main/java/OrderService.java") == "maven"
        for marker, kind in {"pyproject.toml": "python", "package.json": "node",
                             "tsconfig.json": "node", "pom.xml": "maven"}.items():
            assert kind_of(f"some/dir/{marker}") == kind
        assert kind_of("README.md") == "" and kind_of("a/b.txt") == ""

    def test_maven_resources_belong_to_the_maven_project(self):
        for path in ("src/main/resources/application.yml", "svc/src/test/resources/data/orders.json",
                     "src\\main\\resources\\messages.properties", "src/main/resources/banner.txt"):
            assert kind_of(path) == "maven", path
        assert kind_of("src/main/resources/static/app.js") == "node", "a file with a check of its own keeps it"
        for path in ("application.yml", "deploy/application.yml", "src/main/resources.yml", "resources/a.yml"):
            assert kind_of(path) == "", path

    def test_nearest_marker_wins(self, tmp_path):
        touch(tmp_path, "pyproject.toml")
        touch(tmp_path, "aicoder-tui/package.json")
        touch(tmp_path, "aicoder-tui/tsconfig.json")
        touch(tmp_path, "examples/order-service/pom.xml")

        root_python = find_project("aicoder/graph/nodes.py", str(tmp_path))
        assert (root_python.kind, root_python.rel, root_python.marker) == ("python", "", "pyproject.toml")
        assert root_python.id == "python:." and root_python.label == "<workspace root>"

        tui = find_project("aicoder-tui/src/hooks/useBackend.tsx", str(tmp_path))
        assert (tui.kind, tui.rel, tui.marker) == ("node", "aicoder-tui", "package.json")
        assert tui.id == "node:aicoder-tui" and tui.label == "aicoder-tui"

        sample = find_project("examples/order-service/src/main/java/OrderService.java", str(tmp_path))
        assert (sample.kind, sample.rel, sample.marker) == ("maven", "examples/order-service", "pom.xml")
        assert find_project("examples/order-service/pom.xml", str(tmp_path)) == sample, \
            "the marker file belongs to the project it marks"

    def test_a_nested_python_project_is_not_the_root_project(self, tmp_path):
        touch(tmp_path, "pyproject.toml")
        touch(tmp_path, "aicoder-server/pyproject.toml")
        assert find_project("aicoder-server/src/main.py", str(tmp_path)).rel == "aicoder-server"
        assert find_project("aicoder/main.py", str(tmp_path)).rel == ""

    def test_the_search_stops_at_the_workspace_root(self, tmp_path):
        outside, workspace = tmp_path / "outside", tmp_path / "outside" / "ws"
        touch(outside, "pyproject.toml")
        touch(workspace, "mod.py")

        assert find_project("mod.py", str(workspace)) is None, \
            "a marker above the workspace belongs to another tree"
        [(project, files)] = group_changes(["mod.py"], str(workspace)).projects
        assert files == ["mod.py"]
        assert (project.kind, project.rel, project.marker) == ("python", "", ""), \
            "…and Python still gets its syntax check: an implicit project at the root"

    def test_group_changes_places_each_file_once_and_reports_the_rest(self, tmp_path):
        changed = w3_workspace(tmp_path)
        java = "examples/order-service/src/main/java/com/example/orders/OrderService.java"
        touch(tmp_path, "README.md")
        touch(tmp_path, "loose/notes.ts")      # TypeScript with no project around it
        groups = group_changes([*changed, java, "README.md", "loose/notes.ts", changed[0]], str(tmp_path))

        assert [(p.kind, p.rel) for p, _ in groups.projects] == [
            ("python", ""), ("node", "aicoder-tui"), ("maven", "examples/order-service"),
        ]
        assert groups.files_of(groups.projects[0][0]) == ["aicoder/x.py"], "the duplicate counts once"
        assert [(u["path"], u["reason"]) for u in groups.unplaced] == [
            ("README.md", "unsupported_file"), ("loose/notes.ts", "no_project"),
        ]
        assert "tsconfig.json" in groups.unplaced[1]["detail"]

    def test_defaults_say_what_each_project_kind_must_pass(self):
        assert DEFAULT_REQUIRED_CHECKS == {"python": ("syntax_check",), "node": ("type_check",),
                                           "maven": ("project_tests",)}
        assert set(ALL_DEFAULT_REQUIRED_CHECKS) == {"syntax_check", "type_check", "project_tests"}
        assert {"test_subset", "project_tests"} == TEST_CHECKS


# ---------------------------------------------------------------------------
# planner — one plan per project
# ---------------------------------------------------------------------------


class TestPlannerPerProject:
    def test_W3_1_python_at_root_and_one_typecheck_in_the_tui(self, tmp_path, monkeypatch):
        """Python is checked at the root, the TUI is typechecked ONCE, and
        the two results say nothing about each other."""
        changed = w3_workspace(tmp_path)
        versions = versions_of(tmp_path, changed)
        # no Node needed for this hermetic run: whatever the plan asks for
        # resolves to an interpreter that exists
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: sys.executable)

        tasks = plan_verification_tasks(changed, root=str(tmp_path), file_versions=versions)
        [syntax] = [t for t in tasks if t.task_id == "syntax_check"]
        [tsc] = [t for t in tasks if t.task_id == "type_check"]
        assert Path(syntax.cwd) == tmp_path and syntax.argv[3:] == ["aicoder/x.py"]
        assert syntax.files == {"aicoder/x.py": versions["aicoder/x.py"]}
        assert Path(tsc.cwd) == tmp_path / "aicoder-tui", "the TUI's own directory"
        assert tsc.files == {changed[1]: versions[changed[1]], changed[2]: versions[changed[2]]}, \
            "both the .tsx and the .ts are covered by ONE check"
        assert syntax.required and tsc.required

        real_run, seen = run_tree, []

        def tsc_fails(args, *rest, **kwargs):
            seen.append(Path(kwargs["cwd"]))
            if TSC in args:
                return subprocess.CompletedProcess(
                    args, 2,
                    stdout="src/a.tsx(3,7): error TS2322: Type 'string' is not assignable to type 'number'.\n",
                    stderr="",
                )
            return real_run(args, *rest, **kwargs)

        with patch("aicoder.verification.runner.run_tree", side_effect=tsc_fails):
            results = run_verification_tasks([syntax, tsc], root=str(tmp_path)).results
        syntax, failed = results
        assert seen == [tmp_path, tmp_path / "aicoder-tui"]

        assert syntax.status == "passed", "the real py_compile passed"
        assert (failed.status, failed.exit_code, failed.project) == ("failed", 2, "aicoder-tui")
        assert failed.failures == [{
            "test": "src/a.tsx(3,7)", "kind": "types",
            "message": "TS2322: Type 'string' is not assignable to type 'number'.",
            "location": "aicoder-tui/src/a.tsx:3",   # workspace-relative
            "detail": "",
        }]
        # independent: each result is about its own files only
        assert syntax.files == {"aicoder/x.py": versions["aicoder/x.py"]}
        assert set(failed.files) == set(changed[1:])

    def test_a_tsx_edit_alone_triggers_verification(self, tmp_path):
        """Before W3 a .tsx was not a trigger at all: no check was ever planned."""
        w3_workspace(tmp_path)
        assert [t.task_id for t in plan_verification_tasks(["aicoder-tui/src/a.tsx"], root=str(tmp_path))] == ["type_check"]

    def test_a_file_that_cannot_be_placed_for_comes_with_its_reason(self, tmp_path):
        w3_workspace(tmp_path)
        touch(tmp_path, "README.md")
        touch(tmp_path, "loose/notes.ts")
        touch(tmp_path, "only-package.json/package.json")
        touch(tmp_path, "only-package.json/src/index.js")

        unplaced = unplaced_changes(
            ["README.md", "loose/notes.ts", "only-package.json/src/index.js", "aicoder/x.py"], str(tmp_path),
        )
        assert {u["path"]: u["reason"] for u in unplaced} == {
            "README.md": "unsupported_file",
            "loose/notes.ts": "no_project",
            "only-package.json/src/index.js": "no_toolchain_config",
        }
        detail = next(u["detail"] for u in unplaced if u["path"].endswith("index.js"))
        assert "tsconfig.json" in detail and "only-package.json" in detail

    def test_maven_tests_wait_for_the_end_of_the_run_and_use_the_wrapper(self, tmp_path):
        w3_workspace(tmp_path)
        wrapper = touch(tmp_path, f"examples/order-service/{'mvnw.cmd' if os.name == 'nt' else 'mvnw'}", "# w\n")
        java = "examples/order-service/src/main/java/com/example/orders/OrderService.java"
        versions = versions_of(tmp_path, [java])

        assert plan_verification_tasks([java], root=str(tmp_path), file_versions=versions) == [], \
            "no cheap check exists for Java — mvn test is not run after every write"
        [tests] = plan_verification_tasks([java], root=str(tmp_path), file_versions=versions, stage="final")

        assert (tests.task_id, tests.tool, tests.level, tests.required) == ("project_tests", "maven", "strict", True)
        assert Path(tests.cwd) == wrapper.parent and tests.project == "examples/order-service"
        assert tests.needs == ("pom.xml",) and tests.files == versions
        assert tests.timeout_ms >= 300_000, "a first build may download a lot"
        assert tests.argv[0] == ("mvnw.cmd" if os.name == "nt" else "sh")
        assert tests.argv[-1] == "test" and "-Duser.language=en" in tests.argv

    @pytest.mark.parametrize("name", ["pom.xml", "src/main/resources/application.yml",
                                      "src/test/resources/orders.json"])
    def test_maven_configuration_alone_plans_the_projects_tests(self, tmp_path, name):
        w3_workspace(tmp_path)
        path = f"examples/order-service/{name}"
        touch(tmp_path, path, "<project/>\n")
        versions = versions_of(tmp_path, [path])

        assert plan_verification_tasks([path], root=str(tmp_path), file_versions=versions) == []
        [tests] = plan_verification_tasks([path], root=str(tmp_path), file_versions=versions, stage="final")
        assert (tests.task_id, tests.required, tests.files) == ("project_tests", True, versions)
        assert tests.project == "examples/order-service"

    def test_a_policy_without_java_is_not_triggered_by_maven_configuration(self, tmp_path):
        w3_workspace(tmp_path)
        policy = VerificationPolicy(file_trigger_patterns=frozenset({".py"}))
        assert plan_verification_tasks(["examples/order-service/pom.xml"], root=str(tmp_path),
                                       policy=policy, stage="final") == []

    def test_without_a_wrapper_maven_comes_from_path(self, tmp_path):
        w3_workspace(tmp_path)
        java = "examples/order-service/src/main/java/com/example/orders/OrderService.java"
        [tests] = plan_verification_tasks([java], root=str(tmp_path), file_versions=versions_of(tmp_path, [java]),
                                          stage="final")
        assert tests.argv[0] == "mvn"

    def test_a_nested_python_project_is_checked_in_its_own_directory(self, tmp_path):
        touch(tmp_path, "pyproject.toml", "[project]\nname = 'root'\n")
        touch(tmp_path, "aicoder-server/pyproject.toml", "[project]\nname = 'server'\n[tool.ruff]\n")
        touch(tmp_path, "aicoder-server/src/main.py", "x = (\n")
        touch(tmp_path, "aicoder-server/src/test_main.py", "def test_x():\n    assert 1\n")

        syntax, lint, tests = plan_verification_tasks(
            ["aicoder-server/src/main.py"], root=str(tmp_path),
            file_versions=versions_of(tmp_path, ["aicoder-server/src/main.py"]),
        )
        for task in (syntax, lint, tests):
            assert Path(task.cwd) == tmp_path / "aicoder-server" and task.project == "aicoder-server"
        assert syntax.argv[3:] == ["src/main.py"], "project-relative, as the tool sees it"
        assert lint.argv[2] == "ruff", "the nested project's own configuration decides"
        assert tests.argv[3:5] == ["src/test_main.py", "-q"]

    def test_pytest_reports_into_the_agent_state_directory_and_caches_nothing(self, tmp_path):
        touch(tmp_path, "calc.py", "x = 1\n")
        touch(tmp_path, "test_calc.py", "def test_x():\n    assert 1\n")
        [tests] = [t for t in plan_verification_tasks(
            ["calc.py"], root=str(tmp_path), file_versions=versions_of(tmp_path, ["calc.py"]),
        ) if t.task_id == "test_subset"]

        assert Path(report.junit_report(tests.argv)).is_relative_to(tmp_path / ".aicoder" / "checks")
        assert "-x" not in tests.argv, "every failing test is reported, not only the first"
        assert tests.argv[tests.argv.index("-p") + 1] == "no:cacheprovider"
        assert tests.level == "standard" and not tests.required

    def test_required_follows_what_the_task_declares(self, tmp_path):
        changed = [*w3_workspace(tmp_path),
                   "examples/order-service/src/main/java/com/example/orders/OrderService.java"]
        versions = versions_of(tmp_path, changed)

        by_default = plan_verification_tasks(changed, root=str(tmp_path), file_versions=versions)
        assert {t.task_id: t.required for t in by_default} == {"syntax_check": True, "lint": False, "type_check": True}

        declared = plan_verification_tasks(
            changed, root=str(tmp_path), file_versions=versions,
            required_checks=("syntax_check", "test_subset"), stage="final",
        )
        assert {t.task_id for t in declared if t.required} == {"syntax_check"}
        assert {t.task_id for t in declared} == {"syntax_check", "lint", "type_check", "project_tests"}, \
            "everything is still planned at the end of the run — only 'required' follows the declaration"

        narrow = plan_verification_tasks(changed, root=str(tmp_path), file_versions=versions,
                                         required_checks=("syntax_check",))
        assert not [t for t in narrow if t.task_id == "type_check" and t.required]


# ---------------------------------------------------------------------------
# runner — preflight of each toolchain, and what a failed run said
# ---------------------------------------------------------------------------


class TestPreflightOfProjectToolchains:
    def test_a_relative_executable_is_looked_up_where_the_command_runs(self, tmp_path):
        tool = touch(tmp_path, "examples/order-service/tool.cmd", "@exit /b 0\r\n")
        assert _executable_path("tool.cmd", str(tool.parent)) == str(tool.resolve())
        assert _executable_path("tool.cmd", str(tmp_path)) is None, \
            "not AiCoder's working directory — the task's"
        assert _executable_path("nope.cmd", str(tool.parent)) is None

    def test_missing_maven_is_an_environment_error(self, tmp_path, monkeypatch):
        w3_workspace(tmp_path)
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
        result = run_verification_tasks(
            [maven_task(["mvn", "test"], tmp_path / "examples" / "order-service")], root=str(tmp_path),
        ).results[0]
        assert (result.status, result.reason) == ("error", "tool_missing")
        assert "Maven not found" in result.error_message and not result.ran

    def test_missing_jdk_is_an_environment_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv("JAVA_HOME", raising=False)
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "java" else sys.executable)
        task = maven_task([sys.executable, "-c", "raise SystemExit(1)"], tmp_path)

        with patch("aicoder.verification.runner.run_tree") as run:
            result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        run.assert_not_called(), "without a JDK nothing is started"
        assert (result.status, result.reason) == ("error", "interpreter_missing")
        assert "JDK not found" in result.error_message

        jdk = tmp_path / "jdk"
        (jdk / "bin").mkdir(parents=True)
        (jdk / "bin" / ("java.exe" if os.name == "nt" else "java")).write_text("", encoding="utf-8")
        monkeypatch.setenv("JAVA_HOME", str(jdk))
        result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        assert (result.status, result.exit_code) == ("failed", 1), "the JDK found, the command really ran"

    def test_typescript_not_installed_is_an_environment_error(self, tmp_path):
        task = VerificationTask(task_id="type_check", name="t", tool="node",
                                argv=[sys.executable, TSC, "--noEmit"], cwd=str(tmp_path), needs=(TSC,))
        with patch("aicoder.verification.runner.run_tree") as run:
            result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        run.assert_not_called()
        assert (result.status, result.reason) == ("error", "tool_missing")
        assert "dependencies are not installed" in result.error_message

    def test_unresolvable_dependencies_are_not_a_code_failure(self, tmp_path):
        task = maven_task(
            [sys.executable, "-c",
             "print('[ERROR] Failed to execute goal: Could not resolve dependencies for project '\n"
             "      'com.example:order-service:jar:0.1.0: Could not transfer artifact '\n"
             "      'org.springframework.boot:spring-boot-starter-web:jar:3.5.16 from/to central'); "
             "raise SystemExit(1)"],
            tmp_path,
        )
        result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        assert (result.status, result.reason) == ("error", "dependency_unresolved")
        assert not result.ran, "no verdict about the code — nothing for the model to repair"

    def test_compile_error_names_file_line_and_message(self, tmp_path):
        source = touch(tmp_path, "src/main/java/com/example/OrderService.java", "class OrderService {}\n")
        maven_path = "/" + source.as_posix().lstrip("/")      # the way Maven prints it on Windows
        output = (
            "[INFO] Scanning for projects...\n"
            "[INFO] Compiling 4 source files to /x/target/classes\n"
            "[ERROR] COMPILATION ERROR :\n"
            f"[ERROR] {maven_path}:[41,12] cannot find symbol\n"
            "[ERROR]   symbol:   variable foo\n"
            f"[ERROR] {source.as_posix()}:[42,5] ';' expected\n"
            "[ERROR] -> [Help 1]\n"
            "[ERROR] For more information on please read the following articles:\n"
        )
        result = run_verification_tasks(
            [maven_task([sys.executable, "-c", f"print({output!r}); raise SystemExit(1)"], tmp_path,
                        project="order-service")],
            root=str(tmp_path),
        ).results[0]

        assert (result.status, result.failure_kind) == ("failed", "build")
        assert [(f["test"], f["location"], f["message"]) for f in result.failures] == [
            ("compilation", "order-service/src/main/java/com/example/OrderService.java:41",
             "line 41:12 cannot find symbol"),
            ("compilation", "order-service/src/main/java/com/example/OrderService.java:42",
             "line 42:5 ';' expected"),
        ]
        assert "Help" not in result.output_preview and result.signature

    def test_the_complete_output_is_kept_with_the_session(self, tmp_path):
        touch(tmp_path, "bad.py", "def x(:\n")
        result = run_verification_tasks(
            [VerificationTask(task_id="syntax_check", name="s", tool="python",
                              argv=[sys.executable, "-m", "py_compile", "bad.py"], cwd=str(tmp_path))],
            root=str(tmp_path),
        ).results[0]

        log = Path(result.log_path)
        assert log.is_relative_to(tmp_path / ".aicoder" / "checks" / "logs")
        assert "SyntaxError" in log.read_text(encoding="utf-8")
        assert result.failures[0] == {
            "test": "bad.py", "kind": "syntax", "message": "SyntaxError: invalid syntax",
            "location": "bad.py:1", "detail": result.failures[0]["detail"],
        }
        assert "def x(:" in result.failures[0]["detail"] and "^" in result.failures[0]["detail"]

    def test_a_stale_junit_report_is_never_read(self, tmp_path):
        stale = report.artifacts_dir(tmp_path, "stale.xml")
        stale.write_text('<testsuite><testcase name="old"><failure message="old"/></testcase></testsuite>',
                         encoding="utf-8")
        result = run_verification_tasks(
            [VerificationTask(task_id="test_subset", name="t", tool="python",
                              argv=[sys.executable, "-m", "pytest", "-q", f"--junitxml={stale}",
                                    "-p", "no:cacheprovider", "no_such_test_file.py"], cwd=str(tmp_path))],
            root=str(tmp_path),
        ).results[0]
        assert result.failures == [] and "old" not in result.output_preview, \
            "the run died before writing a report; the old one is not its verdict"
        assert not stale.exists() or "old" not in stale.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# command authorization inside sub-projects
# ---------------------------------------------------------------------------


class TestCommandAuthorizationInsideSubProjects:
    def test_the_syntax_check_of_a_nested_project_is_still_the_safe_one(self, tmp_path):
        project = tmp_path / "aicoder-server"
        touch(project, "src/main.py")
        argv = [sys.executable, "-m", "py_compile", "src/main.py"]

        assert assess_argv(argv, str(tmp_path), cwd=str(project)).level is RiskLevel.SAFE
        assert evaluate_command("act", argv, cwd=str(project), approval=None, root=str(tmp_path)).allowed, \
            "parse-only and inside the workspace — auto-approved as before"

    def test_a_path_argument_still_cannot_leave_the_workspace(self, tmp_path):
        project = tmp_path / "sub" / "project"
        project.mkdir(parents=True)
        inside = [sys.executable, "-m", "py_compile", "../../outside.py"]     # <root>/outside.py
        leaving = [sys.executable, "-m", "py_compile", "../../../outside.py"]  # above the root
        assert assess_argv(inside, str(tmp_path), cwd=str(project)).level is RiskLevel.SAFE
        assert assess_argv(leaving, str(tmp_path), cwd=str(project)).level is not RiskLevel.SAFE

        yolo = ApprovalController(AutoApprovalSettings(yolo=True))
        decision = evaluate_command("act", leaving, cwd=str(project), approval=yolo, root=str(tmp_path))
        assert not decision.allowed and not decision.requires_confirmation
        assert "outside workspace" in decision.reason

    def test_project_checks_need_the_users_command_tier(self, tmp_path):
        w3_workspace(tmp_path)
        java = "examples/order-service/src/main/java/com/example/orders/OrderService.java"
        [tests] = plan_verification_tasks([java], root=str(tmp_path), file_versions=versions_of(tmp_path, [java]),
                                          stage="final")
        assert not evaluate_command("act", tests.argv, cwd=tests.cwd, root=str(tmp_path)).allowed
        assert evaluate_command("act", tests.argv, cwd=tests.cwd, approval=ALL_COMMANDS,
                                root=str(tmp_path)).allowed


# ---------------------------------------------------------------------------
# report.py — reading what a check wrote (fixtures in the real formats)
# ---------------------------------------------------------------------------

SUREFIRE = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.example.orders.OrderServicePagingTest">
  <properties><property name="user.home" value="C:/Users/someone"/></properties>
  <testcase name="lastPageMayBePartial" classname="com.example.orders.OrderServicePagingTest" time="0.002">
    <error message="toIndex = 6" type="java.lang.IndexOutOfBoundsException"><![CDATA[java.lang.IndexOutOfBoundsException: toIndex = 6
	at java.base/java.util.ImmutableCollections$AbstractImmutableList.subListRangeCheck(ImmutableCollections.java:276)
	at com.example.orders.OrderService.listByStatus(OrderService.java:47)
	at com.example.orders.OrderServicePagingTest.lastPageMayBePartial(OrderServicePagingTest.java:26)
	at org.junit.jupiter.api.AssertionUtils.fail(AssertionUtils.java:55)
]]></error>
  </testcase>
  <testcase name="csvHeaderUsesSemicolons" classname="com.example.orders.LegacyExportTest" time="0.01">
    <failure message="expected: &quot;id;status&quot; but was: &quot;id,status&quot;" type="org.opentest4j.AssertionFailedError"><![CDATA[org.opentest4j.AssertionFailedError: expected: "id;status" but was: "id,status"
	at com.example.orders.LegacyExportTest.csvHeaderUsesSemicolons(LegacyExportTest.java:11)
]]></failure>
  </testcase>
  <testcase name="filtersByStatusBeforePaging" classname="com.example.orders.OrderServicePagingTest" time="0.085"/>
</testsuite>
"""

PYTEST_JUNIT = """<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest" errors="0" failures="1" skipped="0" tests="2"><testcase classname="tests.test_calc" name="test_add" time="0.001"><failure message="assert -1 == 3&#10; +  where -1 = add(1, 2)">def test_add():
&gt;       assert add(1, 2) == 3
E       assert -1 == 3

tests/test_calc.py:4: AssertionError</failure></testcase><testcase classname="tests.test_calc" name="test_ok" time="0.000"/></testsuite></testsuites>
"""


class TestReadingWhatACheckWrote:
    def test_surefire_failure_names_the_test_the_place_and_the_message(self, tmp_path):
        touch(tmp_path, "src/main/java/com/example/orders/OrderService.java")
        touch(tmp_path, "src/test/java/com/example/orders/LegacyExportTest.java")
        reports = tmp_path / "target" / "surefire-reports"
        reports.mkdir(parents=True)
        (reports / "TEST-com.example.orders.OrderServicePagingTest.xml").write_text(SUREFIRE, encoding="utf-8")

        found = report.collect(maven_task(["mvn", "test"], tmp_path),
                               "[INFO] Tests run: 3, Failures: 1, Errors: 1, Skipped: 0", 1, tmp_path, started=0.0)

        assert (found.environment, found.kind) == ("", "tests")
        assert [(f["test"], f["kind"], f["location"], f["function"], f["message"]) for f in found.failures] == [
            ("com.example.orders.OrderServicePagingTest.lastPageMayBePartial", "error",
             "src/main/java/com/example/orders/OrderService.java:47", "OrderService.listByStatus",
             "IndexOutOfBoundsException: toIndex = 6"),
            ("com.example.orders.LegacyExportTest.csvHeaderUsesSemicolons", "failed",
             "src/test/java/com/example/orders/LegacyExportTest.java:11", "",
             "AssertionFailedError: expected: \"id;status\" but was: \"id,status\""),
        ]
        assert "someone" not in str(found.failures), "system properties never leak into a report"

    def test_pytest_failure_names_test_file_and_line(self, tmp_path):
        junit = tmp_path / "junit.xml"
        junit.write_text(PYTEST_JUNIT, encoding="utf-8")
        found = report.collect(
            VerificationTask(task_id="test_subset", name="t", tool="python",
                             argv=[sys.executable, "-m", "pytest", f"--junitxml={junit}"]),
            "1 failed, 1 passed in 0.43s", 1, tmp_path,
        )
        assert found.failures == [{
            "test": "tests.test_calc.test_add", "kind": "failed",
            "message": "assert -1 == 3\n +  where -1 = add(1, 2)",
            "location": "tests/test_calc.py:4", "function": "",
            "detail": found.failures[0]["detail"],
        }]
        assert found.preview == "1 failed, 1 passed in 0.43s"

    def test_passed_checks_are_summed_up_in_one_line(self, tmp_path):
        maven = report.collect(maven_task(["mvn", "test"], tmp_path),
                               "[INFO] Tests run: 8, Failures: 0, Errors: 0, Skipped: 0\n[INFO] BUILD SUCCESS\n[INFO] Total time:  4.1 s",
                               0, tmp_path)
        pytest_ok = report.collect(VerificationTask(task_id="test_subset", name="t", tool="python", argv=[]),
                                   "3 passed in 0.01s", 0, tmp_path)
        assert maven.preview == "[INFO] Tests run: 8, Failures: 0, Errors: 0, Skipped: 0"
        assert pytest_ok.preview == "3 passed in 0.01s"

    def test_a_report_locked_for_a_moment_is_read_and_one_that_is_gone_is_named(self, tmp_path, monkeypatch):
        """A report written a moment ago can be briefly locked on Windows (a
        scanner reading the new file).  That must not turn a failed check into
        "failed, with nothing to say" — and when a report really is missing,
        the failure says so instead of being silent."""
        junit = tmp_path / "junit.xml"
        junit.write_text(PYTEST_JUNIT, encoding="utf-8")
        task = VerificationTask(task_id="test_subset", name="t", tool="python",
                                argv=[sys.executable, "-m", "pytest", f"--junitxml={junit}"])
        real_open = Path.open
        lock = iter([PermissionError("locked"), PermissionError("locked")])

        def flaky_open(self, *args, **kwargs):
            try:
                raise next(lock)
            except StopIteration:
                return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", flaky_open)
        monkeypatch.setattr(report.time, "sleep", lambda seconds: None)
        found = report.collect(task, "1 failed, 1 passed in 0.43s", 1, tmp_path)
        assert [f["test"] for f in found.failures] == ["tests.test_calc.test_add"]
        assert found.note == ""

        junit.unlink()
        found = report.collect(task, "1 failed, 1 passed in 0.43s", 1, tmp_path)
        assert (found.failures, found.environment) == ([], ""), "still a failure of the code"
        assert "could not be read" in found.note

    def test_a_failed_check_without_details_says_why(self, tmp_path):
        task = VerificationTask(task_id="test_subset", name="t", tool="python", argv=[
            sys.executable, "-c", "raise SystemExit(1)", f"--junitxml={tmp_path / 'none.xml'}",
        ])
        result = run_verification_tasks([task], root=str(tmp_path)).results[0]
        assert (result.status, result.failures) == ("failed", [])
        assert result.error_message.startswith("exited with code 1; JUnit report could not be read")

    def test_the_signature_tells_the_same_failure_from_a_new_one(self):
        same = [{"test": "a", "kind": "error", "message": "x"}]
        assert report.signature("t", same) == report.signature("t", list(reversed(same)))
        assert report.signature("t", same) != report.signature("t", [{"test": "b", "kind": "error", "message": "x"}])
        noisy = 'File "bad.py", line 1\nSyntaxError: invalid syntax\n[INFO] Total time: 4.5 s\n[INFO] Finished at: 2026-12-17T10:00:00'
        retimed = noisy.replace("4.5", "9.9").replace("10:00:00", "11:11:11")
        assert report.signature("s", [], noisy) == report.signature("s", [], retimed)
        assert report.signature("s", [], noisy) != report.signature("s", [], noisy.replace("invalid syntax", "unexpected EOF"))


# ---------------------------------------------------------------------------
# W3-1 / W3-2 — the real toolchains (AICODER_REAL_TOOLS=1)
# ---------------------------------------------------------------------------

#: Probe files written into this repository for the real-toolchain W3-1 run.
#: Deliberately unlike each other: TypeScript silently drops one of two
#: sources whose names differ only in case (``_W3Probe.tsx`` / ``_w3Probe.ts``
#: on Windows), which would hide the very error the case is about.
PROBES = ("aicoder/_w3_probe.py", "aicoder-tui/src/_W3Probe.tsx", "aicoder-tui/src/w3ProbeData.ts")


@needs_real_tools
class TestW3_1_RealTypecheckAndSyntaxCheck:
    def test_python_at_root_tsc_once_in_the_tui_results_independent(self):
        tsc_file = REPO / "aicoder-tui" / "node_modules" / "typescript" / "bin" / "tsc"
        if not tsc_file.is_file():
            import pytest

            pytest.skip("run `npm --prefix aicoder-tui ci` first")
        for rel, content in (
            (PROBES[0], "x = (1, 2)\n"),
            (PROBES[1], "export const fine: number = 1;\n"),
            (PROBES[2], "export const ok: number = 2;\n"),
        ):
            touch(REPO, rel, content)
        try:
            tasks = [t for t in plan_verification_tasks(
                list(PROBES), root=str(REPO), file_versions=versions_of(REPO, list(PROBES)), stage="final",
            ) if t.required]
            assert [t.task_id for t in tasks] == ["syntax_check", "type_check"]

            def run(broken: str) -> list:
                # which side is broken decides which result fails — nothing else
                (REPO / PROBES[0]).write_text("x = (1, 2\n" if broken == "python" else "x = (1, 2)\n",
                                              encoding="utf-8")
                (REPO / PROBES[1]).write_text(
                    "export const broken: number = 'not a number';\n" if broken == "ts"
                    else "export const fine: number = 1;\n", encoding="utf-8")
                fresh = versions_of(REPO, list(PROBES))
                # each task keeps the binding the planner gave it, at the new version
                rebound = [dataclasses.replace(t, files={f: fresh[f] for f in t.files}) for t in tasks]
                return run_verification_tasks(rebound, root=str(REPO)).results

            tsc_cwds: list[str] = []
            real_run = run_tree

            def counting(args, *rest, **kwargs):
                if TSC in args:
                    tsc_cwds.append(kwargs["cwd"])
                return real_run(args, *rest, **kwargs)

            with patch("aicoder.verification.runner.run_tree", side_effect=counting):
                ts_broken, python_broken = run("ts"), run("python")
        finally:
            for rel in PROBES:
                (REPO / rel).unlink(missing_ok=True)

        assert [Path(c) for c in tsc_cwds] == [REPO / "aicoder-tui"] * 2, "one typecheck per plan, in aicoder-tui/"
        assert [{r.task_id: r.status for r in results} for results in (ts_broken, python_broken)] == [
            {"syntax_check": "passed", "type_check": "failed"},
            {"syntax_check": "failed", "type_check": "passed"},
        ], "each result is about its own files only"
        [ts_failure] = [r for r in ts_broken if r.task_id == "type_check"]
        assert ts_failure.failures[0]["location"] == "aicoder-tui/src/_W3Probe.tsx:1"
        assert ts_failure.failures[0]["message"].startswith("TS2322:")
        assert Path(ts_broken[0].cwd) == REPO and Path(ts_failure.cwd) == REPO / "aicoder-tui"
        # … and each result is bound to its own files only
        [syntax_result] = [r for r in ts_broken if r.task_id == "syntax_check"]
        assert list(syntax_result.files) == ["aicoder/_w3_probe.py"], "the per-file check, about its file"
        assert set(ts_failure.files) == {PROBES[1], PROBES[2]}, "the project check, about the TUI's files"


@needs_real_tools
class TestW3_2_ExternalJudgeOnOriginalAndReference:
    def test_original_fails_and_the_reference_passes_the_same_external_tests(self, tmp_path):
        scenario, judge = acceptance_module("scenario"), acceptance_module("judge")
        original = scenario.fresh_sample(tmp_path / "original")
        reference = scenario.fresh_sample(tmp_path / "reference")
        scenario.apply_reference(reference)

        with (tmp_path / "original.log").open("w", encoding="utf-8", newline="\n") as log:
            before = judge.judge(original, log=log)
        with (tmp_path / "reference.log").open("w", encoding="utf-8", newline="\n") as log:
            after = judge.judge(reference, log=log)

        assert before["build"] == "ok", before["build_error"]
        results = {r["id"]: r["status"] for r in before["requirements"]}
        assert results["old_api_compatible"] == "passed", "the old API works before the change"
        assert results["status_filter"] != "passed" and results["page_boundary"] != "passed"
        assert after["build"] == "ok" and after["exit_code"] == 0
        assert {r["id"]: r["status"] for r in after["requirements"]} == {
            "status_filter": "passed", "page_boundary": "passed", "cross_page_no_dup_no_loss": "passed",
            "empty_result": "passed", "old_api_compatible": "passed",
        }
        assert not (original / "target").exists(), "the judge never writes into the sample"
