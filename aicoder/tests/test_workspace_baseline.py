"""W5 / H13 — the workspace baseline and the shell diff (docs/stages/W5.md).

The three kinds of uncommitted change are recorded with digests; a shell
command the policy allowed to run is compared before and after; and what git
cannot see is never claimed.  Everything here runs against real git
repositories in a temporary directory — nothing accepts "a baseline object
exists" as evidence.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess

import pytest

from aicoder.approval import AutoApprovalSettings, ApprovalController
from aicoder.shell_policy import assess
from aicoder.tests import run_harness as h
from aicoder.tests import w5_harness as w
from aicoder.workspace import baseline as wb

GOOD = "def add(a, b):\n    return a + b\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def blob_sha(text: str) -> set[str]:
    """What git may store for *text*: LF, or CRLF when it does not normalise
    line endings (Windows checks out CRLF; with ``autocrlf`` the blob is LF
    and the working file is not)."""
    return {sha(text), sha(text.replace("\n", "\r\n"))}


def three_kinds(tmp_path):
    """A repository with one staged, one unstaged and one untracked file."""
    root = w.workspace(tmp_path, "three", {**w.THREE_KINDS, "calc.py": GOOD})
    w.add_three_git_changes(root)
    return root


def effects_of(root, tool="run_shell") -> list[dict]:
    return [e for ev in h.events(root) if ev["kind"] in ("tool_result", "tool_error")
            for e in (ev["payload"].get("tool_meta") or {}).get("effects", [])
            if (ev["payload"].get("tool_meta") or {}).get("tool_name") == tool]


def run_shell(root, command: str, approval=None):
    coder = h.make_coder(root, ["Running.\n" + w.shell(command), "Done."], approval=approval or h.ALL_COMMANDS)
    return h.run(coder, f"run: {command}")


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------


class TestCapture:
    def test_head_and_three_kinds_with_digests(self, tmp_path):
        root = three_kinds(tmp_path)
        b = wb.capture(str(root))
        assert b.git is True
        assert b.head == h.head(root)
        assert sorted(b.staged) == ["staged.txt"]
        assert sorted(b.unstaged) == ["unstaged.txt"]
        assert sorted(b.untracked) == ["untracked.txt"]

        staged = b.staged["staged.txt"]
        assert staged.worktree == staged.index == w.digest(root / "staged.txt")  # staged == working file
        assert staged.head in blob_sha("s0\n")                                     # what is committed

        unstaged = b.unstaged["unstaged.txt"]
        assert unstaged.worktree == w.digest(root / "unstaged.txt")
        assert unstaged.index in blob_sha("u0\n")                                  # the index still has the commit
        assert unstaged.head in blob_sha("u0\n")

        new = b.untracked["untracked.txt"]
        assert new.worktree == sha("n0\n")
        assert new.index == "" and new.head == ""

    def test_digests_only_never_content(self, tmp_path):
        b = wb.capture(str(three_kinds(tmp_path)))
        text = json.dumps(b.to_dict())
        assert set(b.to_dict()) == {"head", "git", "truncated", "staged", "unstaged", "untracked"}
        for content in ("s1", "u1", "n0", "def add"):
            assert content not in text

    def test_round_trip(self, tmp_path):
        b = wb.capture(str(three_kinds(tmp_path)))
        again = wb.WorkspaceBaseline.from_dict(json.loads(json.dumps(b.to_dict())))
        assert again == b

    def test_dirty_paths_and_changed_paths(self, tmp_path):
        b = wb.capture(str(three_kinds(tmp_path)), extra=["calc.py"])
        assert b.dirty_paths() == ["staged.txt", "unstaged.txt", "untracked.txt"]
        assert b.changed_paths() == ["calc.py", "staged.txt", "unstaged.txt", "untracked.txt"]
        assert b.files()["staged.txt"][0] == "staged"          # staged and then edited is still "staged"
        assert b.files()["calc.py"][0] == "clean"

    def test_the_agents_own_state_is_not_the_users_work(self, tmp_path):
        root = w.workspace(tmp_path, "state", {"calc.py": GOOD})
        (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8", newline="")
        h.git(root, "commit", "-q", "-am", "ignore")        # so the only untracked thing is the agent's state
        (root / ".aicoder" / "events").mkdir(parents=True)
        (root / ".aicoder" / "events" / "s.jsonl").write_text("{}\n", encoding="utf-8")
        b = wb.capture(str(root))
        assert b.untracked == {} and b.staged == {} and b.unstaged == {}

    def test_clean_tracked_paths_asked_about_are_seen(self, tmp_path):
        root = w.workspace(tmp_path, "clean", {"calc.py": GOOD, "sub/x.txt": "x\n"})
        b = wb.capture(str(root), extra=["calc.py", "sub/x.txt"])
        assert b.staged == b.unstaged == b.untracked == {}
        calc = b.others["calc.py"]
        assert calc.worktree == w.digest(root / "calc.py")              # the bytes as checked out
        assert calc.index == calc.head and calc.head in blob_sha(GOOD)   # the bytes as committed
        assert b.others["sub/x.txt"].worktree == w.digest(root / "sub" / "x.txt")

    def test_without_a_repository(self, tmp_path):
        root = tmp_path / "plain"
        root.mkdir()
        (root / "a.txt").write_text("a\n", encoding="utf-8", newline="")
        b = wb.capture(str(root), extra=["a.txt"])
        assert b.git is False and b.head == ""
        assert b.others["a.txt"].worktree == sha("a\n")

    def test_repository_without_a_commit(self, tmp_path):
        root = tmp_path / "nocommit"
        root.mkdir()
        h.git(root, "init", "-q")
        (root / "new.txt").write_text("n\n", encoding="utf-8", newline="")
        h.git(root, "add", "new.txt")
        b = wb.capture(str(root))
        assert b.git is True and b.head == ""
        assert list(b.staged) == ["new.txt"]
        assert b.staged["new.txt"].index == sha("n\n") and b.staged["new.txt"].head == ""

    def test_workspace_below_the_repository_root(self, tmp_path):
        root = w.workspace(tmp_path, "repo", {"sub/calc.py": GOOD, "top.txt": "t\n"})
        (root / "sub" / "calc.py").write_text("x\n", encoding="utf-8", newline="")
        (root / "top.txt").write_text("u\n", encoding="utf-8", newline="")
        b = wb.capture(str(root / "sub"))
        assert sorted(b.unstaged) == ["calc.py"]  # relative to the workspace, not to the repository
        assert b.unstaged["calc.py"].worktree == sha("x\n")

    def test_too_many_entries_are_flagged_not_dropped_silently(self, tmp_path):
        root = w.workspace(tmp_path, "many", {"calc.py": GOOD})
        for i in range(wb.MAX_ENTRIES + 5):
            (root / f"u{i:03d}.txt").write_text("u\n", encoding="utf-8", newline="")
        b = wb.capture(str(root))
        assert len(b.untracked) == wb.MAX_ENTRIES and b.truncated is True

    def test_capture_changes_nothing(self, tmp_path):
        root = three_kinds(tmp_path)
        before = (h.git(root, "status", "--porcelain"), h.git(root, "diff", "--cached"), h.git(root, "diff"))
        wb.capture(str(root), extra=["calc.py"])
        after = (h.git(root, "status", "--porcelain"), h.git(root, "diff", "--cached"), h.git(root, "diff"))
        assert before == after
        assert not h.events(root)  # no run, no log


# ---------------------------------------------------------------------------
# differences between two scans
# ---------------------------------------------------------------------------


class TestDelta:
    def test_delta_names_what_changed_and_how(self, tmp_path):
        root = three_kinds(tmp_path)
        before = wb.capture(str(root))
        (root / "staged.txt").write_text("s2\n", encoding="utf-8", newline="")  # edited on top of the staged version
        (root / "fresh.txt").write_text("f\n", encoding="utf-8", newline="")
        after = wb.recapture(str(root), before)
        changed = {c["path"]: c for c in wb.delta(before, after)}
        assert sorted(changed) == ["fresh.txt", "staged.txt"]
        assert changed["fresh.txt"]["was"] is None and changed["fresh.txt"]["now"]["category"] == "untracked"
        assert changed["staged.txt"]["was"]["worktree"] == sha("s1\n")
        assert changed["staged.txt"]["now"]["worktree"] == sha("s2\n")
        assert changed["staged.txt"]["now"]["index"] == sha("s1\n")  # the index did not move

    def test_shell_effects_created_modified_deleted(self, tmp_path):
        root = w.workspace(tmp_path, "fx", {"calc.py": GOOD, "gone.txt": "g\n"})
        as_checked_out = w.digest(root / "calc.py")
        before = wb.capture(str(root), extra=["calc.py", "gone.txt"])
        (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8", newline="")
        (root / "new.txt").write_text("n\n", encoding="utf-8", newline="")
        (root / "gone.txt").unlink()
        effects = {(e.action, e.path): e for e in wb.shell_effects(before, wb.recapture(str(root), before))}
        assert set(effects) == {("modified", "calc.py"), ("created", "new.txt"), ("deleted", "gone.txt")}
        assert effects[("modified", "calc.py")].before == as_checked_out
        assert effects[("modified", "calc.py")].after == w.digest(root / "calc.py")
        assert effects[("created", "new.txt")].before == ""
        assert effects[("deleted", "gone.txt")].after == ""
        assert {e.tool for e in effects.values()} == {"run_shell"}

    def test_index_only_change_is_not_a_file_effect(self, tmp_path):
        root = w.workspace(tmp_path, "idx", {"calc.py": GOOD})
        (root / "calc.py").write_text("c\n", encoding="utf-8", newline="")  # unstaged before the command
        before = wb.capture(str(root), extra=["calc.py"])
        h.git(root, "add", "calc.py")                                        # the command stages it
        after = wb.recapture(str(root), before)
        assert wb.shell_effects(before, after) == []      # same bytes: `git add` changed the index only
        assert wb.index_changes(before, after) == [{"path": "calc.py", "was": sha(GOOD), "now": sha("c\n")}]


class TestAttributable:
    @pytest.mark.parametrize("command, expected", [
        ("touch a.txt", True),
        ("mkdir -p a/b", True),
        ("touch ../outside.txt", False),       # writes outside the workspace
        ("touch a.txt && rm b.txt", False),    # an operator: one more command may hide behind it
        ("npm run build", False),              # not a file-only command
        ("", False),
    ])
    def test_only_simple_routine_creation_inside_the_workspace(self, tmp_path, command, expected):
        (tmp_path / "a").mkdir()
        root = w.workspace(tmp_path / "a", "ws", {"calc.py": GOOD})
        (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
        level = assess(command, str(root)).level
        assert wb.attributable(command, level, str(root)) is expected

    def test_a_high_risk_command_is_never_attributable_even_if_simple(self, tmp_path):
        root = w.workspace(tmp_path, "ws", {"calc.py": GOOD})
        assert wb.attributable("rm calc.py", assess("rm calc.py", str(root)).level, str(root)) is False


# ---------------------------------------------------------------------------
# through the runtime: what a shell round records
# ---------------------------------------------------------------------------


class TestShellDiffInARun:
    def test_any_other_write_command_reports_the_diff_and_what_was_not_seen(self, tmp_path):
        root = w.workspace(tmp_path, "echo", {"calc.py": GOOD})
        result = run_shell(root, "echo hi > out.txt")
        actions = sorted((e["action"], e["path"]) for e in effects_of(root))
        assert actions == [("created", "out.txt"), ("unseen", "")], result.reason
        created = next(e for e in effects_of(root) if e["path"] == "out.txt")
        assert created["after"] == w.digest(root / "out.txt") and created["before"] == ""
        assert "out.txt" in result.changed_files
        assert (result.unresolved_changes, result.unseen_commands) == (0, 1)
        assert (result.status, result.finish_reason) == ("succeeded", "documents_only")
        assert "未核实" in result.reason               # git cannot see everything this command did

    def test_a_command_with_no_visible_effect_still_leaves_its_mark(self, tmp_path):
        """The ledger counts an empty change set as "nothing" by length; the
        counter of commands must not disappear with it."""
        root = w.workspace(tmp_path, "cd", {"calc.py": GOOD})
        (root / "sub").mkdir()
        result = run_shell(root, "cd sub")
        assert [e["action"] for e in effects_of(root)] == ["unseen"]
        assert result.changed_files == {}
        assert (result.unresolved_changes, result.unseen_commands) == (0, 1)
        assert [f["payload"]["finish_reason"] for f in h.finished(root)] == ["requirement_unmet"]  # no change made either

    def test_a_read_only_command_has_no_effects(self, tmp_path):
        root = w.workspace(tmp_path, "ro", {"calc.py": GOOD})
        result = run_shell(root, "git status")
        assert effects_of(root) == []
        assert result.unresolved_changes == 0

    @pytest.mark.skipif(shutil.which("touch") is None, reason="needs the touch command")
    def test_a_routine_creation_command_is_attributed(self, tmp_path):
        root = w.workspace(tmp_path, "touch", {"calc.py": GOOD})
        result = run_shell(root, "touch made.txt", approval=w.EDITS_OK)   # LOW: act mode needs no confirmation
        assert [(e["action"], e["path"]) for e in effects_of(root)] == [("created", "made.txt")]
        assert "made.txt" in result.changed_files
        assert result.unresolved_changes == 0        # the whole effect of `touch made.txt` is that file

    def test_the_diff_sees_the_files_the_run_already_changed(self, tmp_path):
        """A file the run created is not in any git list yet; the scan after
        a later command must still look at it."""
        root = w.workspace(tmp_path, "seen", {"calc.py": GOOD})
        script = ["First.\n" + w.write("new.py", "x = 1\n"),
                  "Then.\n" + w.shell("echo more >> new.py"), "Done."]
        edits_and_commands = ApprovalController(AutoApprovalSettings(edit_files=True, execute_all_cmds=True))
        result = h.run(h.make_coder(root, script, approval=edits_and_commands), "write then append")
        later = [e for e in effects_of(root) if e["path"] == "new.py" and e["action"] == "modified"]
        assert later and later[0]["before"] != later[0]["after"]
        assert result.changed_files["new.py"] == w.digest(root / "new.py")


def test_subprocess_git_is_available():
    """The module shells out to git; the suite's other git helpers use GitPython."""
    out = subprocess.run(["git", "--version"], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.startswith("git version")
