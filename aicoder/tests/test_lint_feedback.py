"""The model is told what its change broke, not what was in the file before."""
from types import SimpleNamespace

import pytest

from aicoder.coders.touched_files import TouchedFiles
from aicoder.graph import nodes
from aicoder.recovery.journal import Progress, fold_event
from aicoder.verification import planner, runner
from aicoder.verification.planner import format_failure_feedback
from aicoder.verification.report import _lint

CONCISE = (
    "pkg/a.py:2:1: UP035 [*] Import from `collections.abc` instead: `Callable`\n"
    "pkg/a.py:3:101: E501 Line too long (126 > 100)\n"
    "Found 2 errors.\n"
)
FULL = (
    "UP035 [*] Import from `collections.abc` instead: `Callable`\n --> pkg/a.py:2:1\n  |\n"
    "2 | from typing import Callable\n  | ^^^\nhelp: Import from `collections.abc`\n\n"
    "E501 Line too long (126 > 100)\n --> pkg\\a.py:3:101\n  |\n3 | x = 1\n  |\n\nFound 2 errors.\n"
)


@pytest.mark.parametrize("output", [CONCISE, FULL])
def test_both_ruff_forms_are_read_alike(output):
    assert [(f["test"], f["location"]) for f in _lint(output)] == [
        ("pkg/a.py UP035 Import from `collections.abc` instead: `Callable`", "pkg/a.py:2"),
        ("pkg/a.py E501 Line too long (126 > 100)", "pkg/a.py:3"),
    ]


def test_flake8_syntax_errors_and_repeats():
    found = _lint("a.py:1:8: E999 SyntaxError: invalid syntax\n"
                  "a.py:4:1: F811 redefinition of unused 'os' from line 1\n"
                  "a.py:9:1: F811 redefinition of unused 'os' from line 6\n")
    assert [f["test"] for f in found] == [
        "a.py E999 SyntaxError: invalid syntax",
        "a.py F811 redefinition of unused 'os' from line N",
        "a.py F811 redefinition of unused 'os' from line N (#2)",
    ]
    assert _lint("invalid-syntax: Expected a parameter\n --> b.py:1:7\n")[0]["location"] == "b.py:1"
    assert _lint("Traceback (most recent call last):\nboom\n") == []


def lint_result(required=False, **kw):
    return {"task_id": "lint", "status": "failed", "required": required, "failure_kind": "lint",
            "failures": _lint(CONCISE), **kw}


OLD, NEW = (f["test"] for f in _lint(CONCISE))


def test_old_problems_of_an_optional_lint_are_not_reported():
    assert format_failure_feedback({"results": [lint_result(preexisting=[OLD, NEW])]}) == ""
    text = format_failure_feedback({"results": [lint_result(preexisting=[OLD])]})
    assert "E501" in text and "UP035" not in text and "1 problem(s)" in text
    assert "Fix these" not in text and "do not decide the result" in text


def test_a_required_lint_must_still_be_fixed():
    text = format_failure_feedback({"results": [lint_result(required=True, preexisting=[OLD])]})
    assert "Fix these" in text and "UP035" in text and "already failing before this run" in text


def test_required_and_optional_failures_are_kept_apart():
    broken = {"task_id": "syntax_check", "status": "failed", "required": True, "output_preview": "bad"}
    tests = {"task_id": "test_subset", "status": "failed", "required": False, "output_preview": "1 failed"}
    text = format_failure_feedback({"results": [tests, broken]})
    must, optional = text.split("\n\n")
    assert "syntax_check" in must and "test_subset" in optional
    assert "fix what your change caused" in optional


# -- through the nodes, with a linter of our own ------------------------------

LINTER = """import sys
bad = 0
for path in [a for a in sys.argv[1:] if a.endswith(".py")]:
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        for word in ("OLD", "FRESH"):
            if word in line:
                bad = 1
                print(f"{path}:{n}:1: X100 found {word}")
sys.exit(bad)
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "flake8.py").write_text(LINTER)
    (tmp_path / "calc.py").write_text("x = 1  # OLD\n")
    monkeypatch.setattr(planner, "_installed", {"flake8"}.__contains__)
    monkeypatch.setattr(runner, "_missing_module", lambda argv: "" if argv[2] in ("flake8", "py_compile") else argv[2])
    coder = SimpleNamespace(root=str(tmp_path), touched=TouchedFiles(), _approval=None, working_set=None)
    events = []
    monkeypatch.setattr(nodes, "_get_coder", lambda state: coder)
    monkeypatch.setattr(nodes, "_get_event_store", lambda state: SimpleNamespace(
        append=lambda **e: events.append(e)))
    monkeypatch.setattr(nodes, "journal_for", lambda coder: None)
    from aicoder import permission_service
    monkeypatch.setattr(permission_service, "evaluate_command", lambda *a, **k: SimpleNamespace(allowed=True, reason=""))
    state = {"mode": "act", "root": str(tmp_path), "loop_count": 1, "session_id": "s"}
    return SimpleNamespace(root=tmp_path, coder=coder, state=state, events=events)


def change(project, text, baselines):
    (project.root / "calc.py").write_text(text)
    effect = {"action": "modified", "path": "calc.py", "before": "0", "after": str(len(text)), "tool": "edit_file"}
    project.coder.touched.apply_effects([effect])
    result = nodes.verify_node({**project.state, "baselines": baselines,
                                "tool_observations": [{"tool_name": "edit_file", "effects": [effect]}]})
    notice = [o for o in result.get("tool_observations", []) if o["tool_name"] == "verification"]
    return result, (notice[0]["error"] if notice else "")


def test_an_edit_next_to_an_old_problem_is_not_sent_back(project):
    baselines = {}
    nodes._take_lint_baseline(project.state, "./calc.py", baselines)
    assert baselines["lint@."]["failing"] == ["calc.py X100 found OLD"]
    result, notice = change(project, "import os\n\nx = 2  # OLD\n", baselines)   # the old problem moved
    assert notice == ""
    assert [d["action"] for d in result["round_decisions"]] == ["none"]
    _result, notice = change(project, "x = 2  # OLD\ny = 1  # FRESH\n", baselines)
    assert "FRESH" in notice and "OLD" not in notice


def test_lint_informs_the_model_and_never_stops_the_run(project):
    baselines, rounds = {}, []
    nodes._take_lint_baseline(project.state, "calc.py", baselines)
    for n in range(6):
        project.state["verification_results"] = rounds
        result, notice = change(project, f"x = {n}  # OLD\ny = {n}  # FRESH\n", baselines)
        rounds = result["verification_results"]
        assert "FRESH" in notice, "the model still hears of it"
        assert not result.get("halt_requested") and nodes.route_after_verify(result) == "continue"


def test_old_problems_are_no_attempt(project):
    baselines, rounds = {}, []
    nodes._take_lint_baseline(project.state, "calc.py", baselines)
    for n in range(4):
        project.state["verification_results"] = rounds
        rounds = change(project, f"x = {n}  # OLD\n", baselines)[0]["verification_results"]
    project.state["verification_results"] = rounds
    result, _ = change(project, "x = 9  # OLD\ny = 1  # FRESH\n", baselines)
    assert "Attempt 1/3" in result["round_decisions"][0]["reason"]


def test_the_baseline_is_taken_once_and_before_the_first_write_only(project):
    baselines = {}
    nodes._take_lint_baseline(project.state, "calc.py", baselines)
    nodes._take_lint_baseline(project.state, "calc.py", baselines)
    assert len(project.events) == 1
    change(project, "x = 1  # FRESH\n", baselines)
    untouched = {}
    nodes._take_lint_baseline(project.state, "calc.py", untouched)   # e.g. after a resume
    nodes._take_lint_baseline(project.state, "missing.py", untouched)
    nodes._take_lint_baseline(project.state, "", untouched)
    assert untouched == {}


def test_a_resumed_run_knows_what_failed_before():
    progress = Progress()
    for payload in ({"task_id": "lint", "status": "failed", "failing_tests": ["a"]},
                    {"task_id": "lint", "status": "failed", "failing_tests": ["b"]},
                    {"task_id": "test_subset", "status": "failed", "failing_tests": ["t"]}):
        fold_event(progress, {"kind": "baseline_result", "payload": payload, "seq": 1, "iteration": 1})
    assert progress.baselines["lint@."]["failing"] == ["a", "b"]
    assert progress.baselines["test_subset@."]["failing"] == ["t"]
