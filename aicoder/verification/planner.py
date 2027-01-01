"""Verification planner — derive verification tasks from changed files.

Instead of hardcoded commands, the planner maps each changed file to
project-appropriate checks, detecting the project's configured tooling:

- syntax:   ``py_compile`` on the changed Python files, with the interpreter
             running AiCoder
- lint:     ``ruff`` when the project configures it (``[tool.ruff]`` or
             ``ruff.toml``), else ``flake8``; a project that configures
             neither gets the one that is installed
- typecheck: ``mypy`` only when the project configures it (``[tool.mypy]`` or
             ``mypy.ini``); TypeScript / JavaScript files get the project's
             own ``tsc --noEmit`` when a ``tsconfig.json`` exists
- tests:    a pytest task is planned ONLY when matching test files resolve
             for the changed sources — never the full suite via an empty
             argument list; a Maven project gets ``mvn test`` through its
             own wrapper

W1 / H03: every planned task carries a concrete ``argv`` and ``cwd``, so the
runner needs no shell and no command-string concatenation — a path with
spaces is one argument.  ``command`` stays as the readable template.

W3 / H07: tasks are planned PER PROJECT.  ``verification/project`` finds the
project that owns each changed file (nearest ``pyproject.toml`` /
``package.json`` / ``tsconfig.json`` / ``pom.xml`` up to the workspace
root); every task of a project runs in that project's directory with its
own tooling and covers all of the run's changed files there — so editing a
``.py``, a ``.tsx`` and a ``.ts`` plans one Python syntax check at the
root and ONE typecheck in the TUI directory, and the two results say nothing
about each other.  Files that cannot be placed are reported with the reason
(:func:`unplaced_changes`).

When a check runs is its level: cheap checks (``light`` / ``standard``)
follow every write, a test suite (``strict``) runs once before the run ends
— see ``stage``.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

from . import report
from .policy import _VERIFICATION_LEVEL_ORDER, VerificationPolicy
from .project import (
    ALL_DEFAULT_REQUIRED_CHECKS,
    MAVEN,
    NODE,
    TSC,
    ProjectRef,
    check_applies,
    group_changes,
    kind_of,
    maven_command,
    triggers_verification,
)
from ..python_env import python_with
from .types import VerificationTask

#: stage -> highest task level that runs then.
STAGES = {"after_write": "standard", "final": "strict"}

MAVEN_TEST_TIMEOUT_MS = 600_000  # a first build may download a lot


def _python() -> str:
    """The interpreter running AiCoder — the one whose syntax rules apply."""
    return sys.executable or "python"


def plan_verification_tasks(
    changed_files: list[str],
    root: str = ".",
    mode: str = "act",
    policy: VerificationPolicy | None = None,
    file_versions: dict[str, str] | None = None,
    *,
    required_checks: Sequence[str] | None = None,
    stage: str = "after_write",
    run_files: dict[str, str] | None = None,
) -> list[VerificationTask]:
    """Plan verification tasks for *changed_files* under project at *root*.

    ``changed_files`` are workspace-relative posix paths; ``file_versions``
    maps each of them to the sha256 of the version about to be checked, and
    is attached to every task so its result is bound to that version.

    ``required_checks`` are the check kinds the task declares; a task is
    ``required`` when its kind is among them (the project kinds' defaults
    when nothing is declared).  ``stage`` decides which levels run: cheap
    checks right after a write, test suites only at the end of the run.

    ``run_files`` are ALL the files the run has changed so far, with their
    current digests.  A check that looks at a whole project — its test
    suite, its typecheck — speaks about every one of them, not only about
    the files of this round: after a one-file repair the earlier result of
    such a check must not keep speaking for the files that did not change.
    """
    policy = policy or VerificationPolicy()
    # After a write the mode decides how much checking is worth it (a
    # read-only mode keeps to the light checks); before the run ends every
    # project gets what it requires, whatever the mode.
    levels = _VERIFICATION_LEVEL_ORDER
    level_rank = (
        levels[STAGES[stage]] if stage == "final"
        else min(levels[policy.effective_level(mode)], levels[STAGES[stage]])
    )
    versions = file_versions or {}
    run_versions = run_files or {}
    required = (
        set(required_checks) if required_checks is not None else set(ALL_DEFAULT_REQUIRED_CHECKS)
    )

    # Extension trigger gate (same semantics as select_verification_tasks)
    if changed_files is not None and policy.file_trigger_patterns:
        has_trigger = any(
            triggers_verification(f, policy.file_trigger_patterns) for f in changed_files
        )
        if not has_trigger:
            return []

    whole_run = {p.id: fs for p, fs in group_changes(list(run_versions), root).projects}
    planned: list[VerificationTask] = []
    for project, files in group_changes(changed_files or [], root).projects:
        earlier = {f: run_versions[f] for f in whole_run.get(project.id, [])}
        planned += _plan_project(project, files, versions, required, root, earlier)

    # One task per (working directory, check kind): two changed files of one
    # project never start the same check twice.
    selected: list[VerificationTask] = []
    seen: set[tuple[str, str]] = set()
    for task in planned:
        if _VERIFICATION_LEVEL_ORDER.get(task.level, 1) > level_rank:
            continue
        if task.task_id in policy.blocked_tasks:
            continue
        if policy.allowed_tasks and task.task_id not in policy.allowed_tasks:
            continue
        key = (task.cwd, task.task_id)
        if key in seen:
            continue
        seen.add(key)
        selected.append(task)
    return selected


def unplaced_changes(changed_files: list[str], root: str = ".") -> list[dict]:
    """Changed files no check can be planned for, each with its reason.

    W3 / H07 — "give the reason when a file cannot be placed": an unsupported
    file type, a known type with no project marker up to the workspace root,
    or a Node project without a ``tsconfig.json`` (nothing to type-check with).
    """
    groups = group_changes(changed_files or [], root)
    out = list(groups.unplaced)
    for project, files in groups.projects:
        if project.kind == NODE and not (Path(project.root) / "tsconfig.json").is_file():
            out += [
                {"path": f, "reason": "no_toolchain_config",
                 "detail": f"no tsconfig.json in {project.label}: "
                           "there is nothing to type-check with"}
                for f in files
            ]
    return out


def _plan_project(
    project: ProjectRef, files: list[str], versions: dict[str, str], required: set[str], root: str,
    whole_run: dict[str, str] | None = None,
) -> list[VerificationTask]:
    """The checks of ONE project for its changed files, run in its directory.

    A task is ``required`` when its check kind is required AND that kind
    speaks about the files it checks — so mypy, which shares the
    ``type_check`` id with ``tsc``, is never required for Python files.

    Per-file checks (syntax, lint, mypy) are about ``files``.  A check that
    looks at the whole project (its test suite, ``tsc``) is about every file
    the run changed there — ``whole_run`` — at its current version.
    """
    rel = _project_paths(project, files)
    common = dict(cwd=project.root, project=project.rel)
    tasks: list[VerificationTask] = []
    everything = dict(whole_run or {})

    def is_required(check_id: str, about: list[str]) -> bool:
        return check_id in required and all(check_applies(check_id, f) for f in about)

    def whole(about: list[str]) -> dict[str, str]:
        """``about`` plus every other file the run changed in this project."""
        return {**everything, **{f: versions.get(f, "") for f in about}}

    py_ws = [f for f in files if f.endswith(".py")]
    py = [f for f in rel if f.endswith(".py")]
    if py:
        bound = {f: versions.get(f, "") for f in py_ws}
        tasks.append(VerificationTask(
            task_id="syntax_check",
            name="Python Syntax Check",
            command="python -m py_compile {files}",
            argv=[_python(), "-m", "py_compile", *py],
            required=is_required("syntax_check", py_ws),
            timeout_ms=30_000,
            level="light",
            files=bound,
            tool="python",
            **common,
        ))
        tasks.append(_lint_task(py, bound, is_required("lint", py_ws), common))
        if _project_configures_mypy(project.root):
            tasks.append(VerificationTask(
                task_id="type_check",
                name="Type Check (mypy)",
                command="python -m mypy {files} --no-error-summary",
                argv=[_python(), "-m", "mypy", *py, "--no-error-summary"],
                required=is_required("type_check", py_ws),
                timeout_ms=90_000,
                level="standard",
                files=dict(bound),
                tool="python",
                **common,
            ))
        test_files = _resolve_test_files(project.root, py)
        if test_files:
            # One report file per (project, test files): the same plan always
            # writes the same file, and the runner clears it before the run.
            key = hashlib.sha1(chr(10).join(test_files).encode()).hexdigest()[:10]
            junit = report.artifacts_dir(root, f"pytest-{_slug(project.id)}-{key}.xml")
            tasks.append(VerificationTask(
                task_id="test_subset",
                name="Related Tests",
                command=f"python -m pytest {' '.join(test_files)} -q",
                # every failing test at once (no -x); the report goes to the
                # agent state directory, and so does the cache
                argv=[python_with("pytest", project.root, root), "-m", "pytest", *test_files, "-q", "--tb=short",
                      "-p", "no:cacheprovider", f"--junitxml={junit}"],
                required=is_required("test_subset", py_ws),
                timeout_ms=180_000,
                level="standard",
                files=whole(py_ws),
                tool="python",
                **common,
            ))

    if any(kind_of(f) == NODE for f in files) and (Path(project.root) / "tsconfig.json").is_file():
        tasks.append(VerificationTask(
            task_id="type_check",
            name="TypeScript Type Check",
            command="tsc --noEmit",
            argv=[shutil.which("node") or "node", TSC, "--noEmit", "--pretty", "false"],
            required=is_required("type_check", files),
            timeout_ms=180_000,
            level="standard",
            files=whole(files),
            tool="node",
            needs=(TSC,),
            **common,
        ))

    if any(kind_of(f) == MAVEN for f in files):
        tasks.append(VerificationTask(
            task_id="project_tests",
            name="Maven Tests",
            command="mvn test",
            argv=[*maven_command(project.root), "test"],
            required=is_required("project_tests", files),
            timeout_ms=MAVEN_TEST_TIMEOUT_MS,
            level="strict",
            files=whole(files),
            tool="maven",
            needs=("pom.xml",),
            **common,
        ))
    return tasks


def _project_paths(project: ProjectRef, files: list[str]) -> list[str]:
    """The changed files as the project's own tools see them: relative to the
    project directory, posix."""
    if not project.rel:
        return list(files)
    prefix = project.rel + "/"
    return [
        f[len(prefix):] if f.startswith(prefix)
        else os.path.relpath(f, project.rel).replace("\\", "/")
        for f in files
    ]


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[-60:]


def _lint_task(
    py_files: list[str], files: dict[str, str], required: bool, common: dict,
) -> VerificationTask:
    if _project_configures_ruff(common["cwd"]):
        tool, extra = "ruff", []
    elif not _installed("flake8") and _installed("ruff"):
        # Nobody chose ruff here: errors only. Its default rules differ from
        # version to version and include style.
        tool, extra = "ruff", ["--select", "E4,E7,E9,F"]
    else:
        tool, extra = "flake8", ["--max-line-length=120"]
    return VerificationTask(
        task_id="lint",
        name=f"Lint ({tool})",
        command=f"python -m {tool} check {{files}}",
        argv=[_python(), "-m", tool, *(["check"] if tool == "ruff" else []), *py_files, *extra],
        required=required,
        timeout_ms=60_000,
        level="standard",
        files=dict(files),
        tool="python",
        **common,
    )


def _project_configures_ruff(root: str) -> bool:
    return _pyproject_has_section(root, "tool.ruff") or any(
        (Path(root) / name).is_file() for name in ("ruff.toml", ".ruff.toml"))


def _installed(module: str) -> bool:
    """Whether the interpreter the linters run with has *module*."""
    return importlib.util.find_spec(module) is not None


def _project_configures_mypy(root: str) -> bool:
    return (
        _pyproject_has_section(root, "tool.mypy")
        or (Path(root) / "mypy.ini").exists()
    )


def _pyproject_has_section(root: str, section: str) -> bool:
    """Textual section check — avoids tomllib (3.11+) to stay 3.10-compatible."""
    pyproject = Path(root) / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return f"[{section}]" in text


def _resolve_test_files(root: str, py_files: list[str]) -> list[str]:
    """Test files related to the changed sources (by naming convention).

    A changed file that is itself a test counts; otherwise look for the
    sibling test_{stem}.py / {stem}_test.py conventions next to the file or
    in an adjacent tests/ directory.
    """
    test_files: list[str] = []
    root_path = Path(root)
    for f in py_files:
        p = Path(f)
        if p.name.startswith("test_") or p.name.endswith("_test.py"):
            test_files.append(f)
            continue
        stem = p.stem
        parent = p.parent
        for c in (
            parent / f"test_{stem}.py",
            parent / f"{stem}_test.py",
            parent / "tests" / f"test_{stem}.py",
            parent / "test" / f"test_{stem}.py",
        ):
            if (root_path / c).exists():
                test_files.append(c.as_posix())
                break
    return test_files


# ---------------------------------------------------------------------------
# Model-facing text
# ---------------------------------------------------------------------------


def _scope(result: dict) -> str:
    """The project a check ran in — omitted at the workspace root."""
    project = (result.get("project") or "").replace("\\", "/")
    return f" ({project})" if project else ""


def _failure_summary(result: dict) -> str:
    kind = result.get("failure_kind", "")
    count = len(result.get("failures") or [])
    if kind == "tests":
        return f"{count} test(s) failed"
    if kind == "build":
        return "compilation failed"
    if kind == "syntax":
        return "syntax error"
    if kind == "types":
        return f"{count} type error(s)"
    if kind == "lint":
        return f"{count} problem(s)"
    return ""


def _detail(result: dict, limit: int = 400) -> str:
    detail = (result.get("output_preview") or result.get("error_message") or "no output").strip()
    if len(detail) > limit:
        detail = detail[:limit] + "..."
    return detail


def format_failure_feedback(round_dict: dict) -> str:
    """Render a failed verification round as compact model-facing diagnostics.

    A failed check with structured failures names each failing test, where it
    failed and the message; without them it shows the output excerpt.

    Only required checks must be repaired.  An optional one is reported apart,
    and an optional lint without the problems that were there before the run:
    told to "fix these", a real model rewrote code its task never touched.
    """
    results = [r for r in round_dict.get("results", []) if r.get("status") not in ("passed", "skipped")]
    must = [r for r in results if r.get("required", True)]
    optional = [r for r in map(_only_new_lint, (r for r in results if not r.get("required", True))) if r]
    return "\n\n".join(text for text in (
        _render_failures("Verification failed after your edits. Fix these and re-run:", must),
        _render_failures(
            "Optional checks reported problems. They do not decide the result: fix what your change "
            "caused, and leave alone what was there before or has nothing to do with the task:", optional),
    ) if text)


def _only_new_lint(result: dict) -> dict | None:
    if result.get("task_id") != "lint" or not result.get("failures"):
        return result
    known = set(result.get("preexisting") or ())
    new = [f for f in result["failures"] if f.get("test") not in known]
    return {**result, "failures": new} if new else None


def _render_failures(header: str, results: list[dict]) -> str:
    lines: list[str] = []
    for r in results:
        status = r.get("status", "")
        task_id = r.get("task_id", "check")
        label = "FAILED" if status == "failed" else status.upper()
        if status == "failed" and r.get("failures"):
            lines.append(f"- {task_id} {label}{_scope(r)}: {_failure_summary(r)}")
            lines.append(format_failures(r))
            continue
        summary = _failure_summary(r)
        head = f"- {task_id} {label}{_scope(r)}" + (f": {summary}" if summary else "")
        lines.append(f"{head}\n  {_detail(r)}" if status == "failed" else f"{head}: {_detail(r)}")
    if not lines:
        return ""
    return header + "\n" + "\n".join(lines)


def format_failures(result: dict, limit: int = 8) -> str:
    """The structured failures of one result, workspace-relative, with the
    ones already failing before the run marked as such."""
    preexisting = set(result.get("preexisting") or ())
    shown = []
    for failure in (result.get("failures") or [])[:limit]:
        if failure.get("test") in preexisting:
            failure = {**failure, "test": failure["test"] + "  (already failing before this run)"}
        shown.append(report.format_failure(failure))
    rest = len(result.get("failures") or []) - limit
    if rest > 0:
        shown.append(f"  ... and {rest} more (see the check log)")
    return "\n".join(shown)


def format_not_run_feedback(round_dict: dict) -> str:
    """Render checks that did NOT run as a model-facing notice.

    Anything here means there is no evidence for the change: the model must
    not describe it as checked.  Environment errors (missing tool, timeout)
    are reported as such — they are not code failures to "fix".
    """
    lines: list[str] = []
    for r in round_dict.get("results", []):
        if r.get("status") not in ("skipped", "error"):
            continue
        task_id = r.get("task_id", "check")
        detail = (r.get("error_message") or r.get("reason") or "not run").strip()
        lines.append(f"- {task_id}{_scope(r)}: {detail}")
    if not lines:
        return ""
    return (
        "Verification did NOT run for this change, so it is NOT verified. "
        "Do not describe it as checked or passing:\n" + "\n".join(lines)
    )
