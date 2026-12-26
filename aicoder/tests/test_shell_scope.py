"""When git accounts for everything a shell command did to the workspace."""
import subprocess

import pytest

from aicoder.coders.touched_files import TouchedFiles
from aicoder.recovery.journal import OperationJournal, Progress, fold_event
from aicoder.shell_policy import RiskLevel
from aicoder.workspace import baseline


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "calc.py").write_text("x = 1\n")
    (tmp_path / ".gitignore").write_text("ignored/\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "start")
    (tmp_path / "draft.py").write_text("d = 1\n")
    return tmp_path


def effects(root, act):
    """What the journal reports for a command that did *act*."""
    journal = OperationJournal.__new__(OperationJournal)
    journal.root, journal.coder, journal.progress = str(root), None, Progress()
    journal.before_shell()
    act()
    return [(e.action, e.path) for e in journal.after_shell("some command", RiskLevel.MEDIUM)]


def test_nothing_changed(repo):
    assert effects(repo, lambda: None) == [("unseen", "")]


def test_changes_git_shows(repo):
    def act():
        (repo / "new.py").write_text("n = 1\n")
        (repo / "draft.py").write_text("d = 2\n")

    assert effects(repo, act) == [("modified", "draft.py"), ("created", "new.py"), ("unseen", "")]


def test_a_changed_tracked_file_is_seen(repo):
    found = effects(repo, lambda: (repo / "calc.py").write_text("x = 2\n"))
    assert "calc.py" in [path for _action, path in found] and found[-1] == ("unseen", "")


def test_ignored_files_and_caches_do_not_matter(repo):
    def act():
        for name in ("ignored", "__pycache__"):
            (repo / name).mkdir()
            (repo / name / "f.pyc").write_text("x")

    assert effects(repo, act) == [("unseen", "")]


@pytest.mark.parametrize("name", ["calc.py", "draft.py"])
def test_a_deleted_file_leaves_the_scope_unknown(repo, name):
    assert effects(repo, (repo / name).unlink)[-1] == ("unknown", "")


def test_a_commit_leaves_the_scope_unknown(repo):
    assert effects(repo, lambda: git(repo, "commit", "-q", "--allow-empty", "-m", "more"))[-1] == ("unknown", "")


def test_a_nested_repository_leaves_the_scope_unknown(repo):
    def act():
        (repo / "lib").mkdir()
        git(repo / "lib", "init", "-q")
        (repo / "lib" / "a.py").write_text("a = 1\n")
        git(repo / "lib", "add", "-A")
        git(repo / "lib", "commit", "-q", "-m", "a")

    assert effects(repo, act)[-1] == ("unknown", "")


def test_too_many_files_leave_the_scope_unknown(repo, monkeypatch):
    monkeypatch.setattr(baseline, "MAX_ENTRIES", 2)

    def act():
        for i in range(4):
            (repo / f"n{i}.py").write_text("x")

    assert effects(repo, act)[-1] == ("unknown", "")


def test_a_list_git_failed_to_give_is_not_an_empty_one(repo, monkeypatch):
    real = baseline._git

    def act():
        monkeypatch.setattr(baseline, "_git", lambda root, *a, **k: None if a[0] == "ls-files" else real(root, *a, **k))

    assert effects(repo, act)[-1] == ("unknown", "")


def test_without_a_repository_the_scope_is_unknown(tmp_path):
    if baseline.capture(str(tmp_path)).git:
        pytest.skip("the temporary directory is inside a repository")
    assert effects(tmp_path, lambda: (tmp_path / "a.py").write_text("a")) == [("unknown", "")]


def test_the_mark_survives_a_checkpoint_and_a_resume():
    progress = Progress()
    for kind, payload in (("tool_call", {"tool_call_id": "1", "tool_name": "run_shell"}),
                          ("tool_result", {"tool_call_id": "1", "tool_meta": {"effects": [{"action": "unseen"}]}})):
        fold_event(progress, {"kind": kind, "payload": payload, "seq": 1, "iteration": 1})
    assert (progress.unseen, progress.unresolved) == (1, 0)
    assert Progress.from_checkpoint(progress.to_checkpoint()).unseen == 1
    ledger = TouchedFiles()
    ledger.restore({}, 0, progress.unseen)
    assert ledger.apply_effects([{"action": "unseen"}]) == 0
    assert (ledger.unseen, ledger.unresolved, len(ledger)) == (2, 0, 0)
    ledger.clear()
    assert ledger.unseen == 0
