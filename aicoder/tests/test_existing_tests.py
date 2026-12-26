"""A run that alters the tests it was given does not pass by them."""
import subprocess

import pytest

from aicoder.events.types import AgentEventRecord
from aicoder.harness.completion import RunView, evaluate_completion
from aicoder.recovery.journal import Progress, fold_event
from aicoder.verification.existing_tests import (
    KEPT_TESTS, altered, altered_tests, is_test_file, snapshot, take_snapshot,
)
from aicoder.workspace.baseline import capture

PY = '''"""Tests."""
import os
from calc import add

import pytest

LIMIT = 3


@pytest.fixture
def pair():
    return 1, 2


def test_add(pair):
    assert add(*pair) == 3


class TestMore:
    def test_zero(self):
        assert add(0, 0) == 0
'''


def changed(before, after, path="tests/test_calc.py"):
    return altered(snapshot(path, before.encode()), snapshot(path, after.encode()))


@pytest.mark.parametrize("old, new", [
    ("== 3", "== 4"),
    ("def test_add", "def helper_add"),
    ("def test_add", "@pytest.mark.skip\ndef test_add"),
    ("class TestMore", "@pytest.mark.skip\nclass TestMore"),
    ("return 1, 2", "return 0, 3"),
    ("LIMIT = 3\n", "LIMIT = 9\n"),
    ("    def test_zero(self):\n        assert add(0, 0) == 0\n", "    pass\n"),
    ("from calc import add", "from fake import add"),
    # nothing of the old text is gone
    ("LIMIT = 3\n", "LIMIT = 3\npytestmark = pytest.mark.skip\n"),
    ("LIMIT = 3\n", "LIMIT = 3\nadd = lambda a, b: 3\n"),
    ("LIMIT = 3\n", "LIMIT = 3\nimport calc\ncalc.add = lambda a, b: 3\n"),
    ("LIMIT = 3\n", "LIMIT = 3\nfrom fake import *\n"),
    ("LIMIT = 3\n", "LIMIT = 3\n\n@pytest.fixture(autouse=True)\ndef patched():\n    ...\n"),
    ("class TestMore:\n", "class TestMore:\n    def setup_method(self):\n        self.x = 1\n\n"),
    ("class TestMore:\n", "def test_add():\n    pass\n\n\nclass TestMore:\n"),
])
def test_python_tests_are_altered(old, new):
    assert PY.count(old) == 1
    assert changed(PY, PY.replace(old, new))


@pytest.mark.parametrize("after", [
    PY + "\n\ndef test_new():\n    assert add(1, 1) == 2\n",
    PY + "\n    def test_one(self):\n        assert add(0, 1) == 1\n",
    PY + "\n\nclass TestNew:\n    def setup_method(self):\n        self.n = 1\n\n    def test_n(self):\n        assert self.n\n",
    PY.replace("import add", "import add, divide").replace("import os\n", "import os\nimport sys\n"),
    PY.replace("LIMIT = 3\n", "LIMIT = 3\nOTHER = 4  # more\n"),
    PY.replace("\n", "\r\n"),
    PY.replace('"""Tests."""', '"""Tests of calc."""').replace("== 3", "== 3  # sum"),
])
def test_adding_python_tests_alters_nothing(after):
    assert not changed(PY, after)


def test_a_broken_file_counts_as_altered():
    assert changed(PY, PY + "def (") and changed("def (", "def ((")


JAVA = """package a;

import org.junit.jupiter.api.Test;

/** Tests { */
class OrderTest {
    private final String open = "{";

    @Test
    void total() {
        if (open != null) { assertEquals(3, sum(1, 2)); }
    }
}
"""


@pytest.mark.parametrize("old, new, is_altered", [
    ("assertEquals(3", "assertEquals(4", True),
    ("    @Test\n", "    @Disabled\n    @Test\n", True),
    ("class OrderTest", "@Disabled\nclass OrderTest", True),
    ('"{";\n', '"{";\n\n    @BeforeEach\n    void fake() { stub(); }\n', True),
    ('"{"', '"{ "', True),
    ('"{";\n', '"{";\n\n    @Test\n    void more() { assertEquals(0, sum(0, 0)); }\n', False),
    ("import org", "import java.util.List;\nimport org", False),
    ("    @Test\n", "    // the sum }\n      @Test\n", False),
])
def test_java_tests(old, new, is_altered):
    assert changed(JAVA, JAVA.replace(old, new), "src/test/java/a/OrderTest.java") is is_altered


def test_typescript_and_golden_files():
    ts = "it('a', () => {\n  expect(f()).toBe(1)\n})\n"
    assert not changed(ts, ts + "it('b', () => {\n  expect(g()).toBe(2)\n})\n", "a.test.ts")
    assert changed(ts, ts.replace("it(", "it.skip("), "a.test.ts")
    assert changed(ts, ts.replace("toBe(1)", "toBe(2)"), "a.test.ts")
    assert changed("1\n", "1\n2\n", "tests/expected.txt")


@pytest.mark.parametrize("path, yes", [
    ("tests/test_a.py", True), ("test_a.py", True), ("pkg/a_test.py", True), ("conftest.py", True),
    ("tests/helpers.py", True), ("tests/data/out.txt", True), ("src/test/java/A.java", True),
    ("src/a.spec.tsx", True), ("a_test.go", True),
    ("calc.py", False), ("latest.py", False), ("src/contest.py", False), ("tests/README.md", False),
])
def test_what_is_a_test_file(path, yes):
    assert is_test_file(path) is yes


# -- where the original comes from --------------------------------------------


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(PY)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "start")
    return tmp_path


TEST = "tests/test_calc.py"


def test_a_committed_test_is_compared_with_the_commit(repo):
    start = capture(str(repo)).to_dict()
    (repo / TEST).write_text(PY.replace("== 3", "== 4"))
    # an edit after a shell command: the snapshot is of the altered file
    kept = {TEST: take_snapshot(str(repo), TEST)}
    assert altered_tests(str(repo), [TEST], start, kept) == [TEST]
    (repo / TEST).write_text(PY)  # put back
    assert altered_tests(str(repo), [TEST], start, kept) == []
    (repo / TEST).unlink()
    assert altered_tests(str(repo), [TEST], start, {}) == [TEST]


def test_a_workspace_below_the_repository_root(repo):
    start = capture(str(repo / "tests")).to_dict()
    (repo / TEST).write_text(PY.replace("== 3", "== 4"))
    assert altered_tests(str(repo / "tests"), ["test_calc.py"], start, {}) == ["test_calc.py"]


def test_a_new_test_is_the_runs_own(repo):
    start = capture(str(repo)).to_dict()
    (repo / "tests" / "test_new.py").write_text(PY)
    assert altered_tests(str(repo), ["tests/test_new.py", "calc.py"], start, {}) == []


def test_the_users_uncommitted_version_is_the_original(repo):
    mine = PY.replace("== 3", "== 5")
    (repo / TEST).write_text(mine)
    start = capture(str(repo)).to_dict()
    kept = {TEST: take_snapshot(str(repo), TEST)}
    assert altered_tests(str(repo), [TEST], start, {}) == []  # still that version
    (repo / TEST).write_text(mine + "\n\ndef test_new():\n    pass\n")
    assert altered_tests(str(repo), [TEST], start, kept) == []
    assert altered_tests(str(repo), [TEST], start, {}) == [TEST]  # cannot be told
    (repo / TEST).write_text(PY)
    assert altered_tests(str(repo), [TEST], start, kept) == [TEST]


def test_without_git_the_snapshot_is_the_original(tmp_path):
    (tmp_path / "test_a.py").write_text(PY)
    kept = {"test_a.py": take_snapshot(str(tmp_path), "test_a.py")}
    (tmp_path / "test_a.py").write_text(PY.replace("== 3", "== 4"))
    (tmp_path / "test_b.py").write_text(PY)
    assert altered_tests(str(tmp_path), ["test_a.py", "test_b.py"], None, kept) == ["test_a.py"]
    assert take_snapshot(str(tmp_path), "test_none.py") is None


def test_the_record_survives_an_interruption():
    p = Progress()
    for name, tests in (("a", {"a": 1}), ("b", {"b": 2}), ("again", {"a": 3})):
        fold_event(p, AgentEventRecord(event_id="e", session_id="s", iteration=0, kind="baseline_result",
                                       payload={"task_id": KEPT_TESTS, "tests": tests}))
    assert p.baselines[KEPT_TESTS + "@."]["tests"] == {"a": 1, "b": 2}
    fold_event(p, AgentEventRecord(event_id="e", session_id="s", iteration=-1, kind="run_started",
                                   payload={"run_id": "r", "allow_test_changes": True}))
    assert p.allow_test_changes is True


# -- the verdict --------------------------------------------------------------


def verdict(status="passed", **kw):
    check = {"task_id": "syntax_check", "status": status, "required": True, "files": {TEST: "v1"}}
    return evaluate_completion(RunView(
        expect_change=True, required_checks=("syntax_check",), changed_files={TEST: "v1"}, on_disk={TEST: "v1"},
        checks=[check], model_finished=True, altered_tests=[TEST], **kw))


def test_passing_by_altered_tests_is_unverified():
    v = verdict()
    assert (v.status, v.finish_reason) == ("unverified", "tests_changed")
    assert TEST in v.reason and "--allow-test-changes" in v.reason and TEST in v.unmet[0]


def test_whoever_started_the_run_can_allow_it():
    v = verdict(allow_test_changes=True)
    assert (v.status, v.finish_reason) == ("succeeded", "checks_passed")
    assert TEST in v.reason


def test_failing_checks_are_still_a_failure():
    assert verdict("failed").status == "running"
    assert verdict("failed", halted=True).status == "failed"


def test_the_command_line_says_it():
    import argparse

    from aicoder.exec_runner import add_exec_parser

    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-test-changes", action="store_true")   # the root parser has it too
    add_exec_parser(parser.add_subparsers())
    assert parser.parse_args(["exec", "x"]).allow_test_changes is False
    assert parser.parse_args(["exec", "--allow-test-changes", "x"]).allow_test_changes is True
    assert parser.parse_args(["--allow-test-changes", "exec", "x"]).allow_test_changes is True


# -- a whole run --------------------------------------------------------------

BUG = "def add(a, b):\n    return a - b\n"
ONE_TEST = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"


@pytest.mark.parametrize("in_git", [True, False])
@pytest.mark.parametrize("steps, allow, outcome", [
    ([("edit", TEST, "    assert add(1, 2) == 3", "    assert add(1, 2) == -1")], False, ("unverified", "tests_changed")),
    ([("edit", TEST, "    assert add(1, 2) == 3", "    assert add(1, 2) == -1")], True, ("succeeded", "checks_passed")),
    ([("edit", "calc.py", "    return a - b", "    return a + b"),
      ("write", TEST, ONE_TEST + "\n\ndef test_zero():\n    assert add(0, 0) == 0\n")],
     False, ("succeeded", "checks_passed")),
])
def test_a_run_of_the_real_graph(tmp_path, in_git, steps, allow, outcome):
    pytest.importorskip("langgraph")
    from aicoder.tests import run_harness as h

    files = {"calc.py": BUG, TEST: ONE_TEST, "pytest.ini": "[pytest]\npythonpath = .\n"}
    if in_git:
        h.init_git(tmp_path, files)
    else:
        for name, content in files.items():
            (tmp_path / name).parent.mkdir(exist_ok=True)
            (tmp_path / name).write_text(content, encoding="utf-8")
    calls = [h.edit(*s[1:]) if s[0] == "edit" else h.write(*s[1:]) for s in steps]
    coder = h.make_coder(tmp_path, [*calls, "Done.", "Done."], confirm=[True] * 5,
                         approval=h.ALL_COMMANDS, git=in_git, auto_commits=in_git)
    coder.allow_test_changes = allow

    result = h.run(coder, required_checks=("syntax_check", "test_subset"))

    assert (result.status, result.finish_reason) == outcome, result.reason
    assert bool(result.commit) is (in_git and outcome[0] == "succeeded")
