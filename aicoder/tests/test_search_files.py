"""The search tool, and its fallback (no ripgrep on the machine): what they search, what they leave alone.

Without ripgrep the search is pure Python (once also `grep -r`). It used to descend into `.aicoder/` —
the run's own event log, holding the conversation and every tool result — so a search fed the
run its own words, and as the log grew with each round the same search never gave the same
answer: no round looked like the one before, and the budget never saw a stall (Linux CI,
2026-12-24; with ripgrep, which skips hidden entries by default, it never showed).
"""
from __future__ import annotations

import shutil
import subprocess
from types import SimpleNamespace

import pytest

from aicoder.tools.handlers.search_files_handler import SKIP_DIRS, SearchFilesHandler
from aicoder.tools.handlers import search_files_handler as module
from aicoder.tools.result import ToolCall


def workspace_with_own_state(tmp_path):
    """A workspace with one real hit, the agent's event log and a git file beside it."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "calc.py").write_text(
        "def add(a, b):\n    # the needle, once\n    return a + b\n", encoding="utf-8",
    )
    events = tmp_path / ".aicoder" / "events"
    events.mkdir(parents=True)
    log = events / "sess.jsonl"
    log.write_text('{"kind": "user_message", "text": "find the needle"}\n', encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "COMMIT_EDITMSG").write_text("a needle in a commit message\n", encoding="utf-8")
    return log


def search_python(root):
    return SearchFilesHandler()._search_python(str(root), "needle", "", str(root))


class TestTheAgentsOwnStateIsNotSearched:
    def test_pure_python_finds_the_source_and_nothing_of_the_run(self, tmp_path):
        workspace_with_own_state(tmp_path)

        out = search_python(tmp_path)

        assert "calc.py" in out
        assert "Found 1 matches" in out
        assert ".aicoder" not in out
        assert "COMMIT_EDITMSG" not in out

    def test_pure_python_gives_the_same_answer_while_the_log_grows(self, tmp_path):
        log = workspace_with_own_state(tmp_path)
        first = search_python(tmp_path)

        # the run goes on: its log grows, with the hit and the question in it
        with log.open("a", encoding="utf-8") as f:
            for i in range(20):
                f.write(f'{{"kind": "tool_result", "iteration": {i}, "output": "calc.py: the needle"}}\n')

        assert search_python(tmp_path) == first


class TestWhatIsSkippedIsBelowTheWorkspace:
    def test_a_skipped_name_in_the_workspace_path_hides_nothing(self, tmp_path):
        # a workspace that itself sits in a `dist/` or `venv/` directory has files like any other
        for name in ("dist", "venv"):
            inside = tmp_path / name / "project"
            inside.mkdir(parents=True)
            (inside / "a.txt").write_text("needle\n", encoding="utf-8")

            out = SearchFilesHandler()._search_python(str(inside), "needle", "", str(inside))

            assert "a.txt" in out, name

    def test_the_own_state_is_among_the_skipped_directories(self):
        assert ".aicoder" in SKIP_DIRS


# -- both engines give the same answer ----------------------------------------


@pytest.fixture(params=["rg", "python"])
def search(request, tmp_path, monkeypatch):
    if request.param == "rg":
        if shutil.which("rg") is None:
            pytest.skip("needs ripgrep")
        monkeypatch.setattr(SearchFilesHandler, "_search_python", None)   # a failing ripgrep must show
    else:
        monkeypatch.setattr(SearchFilesHandler, "_search_rg", lambda *a: None)
    files = {
        "src/a.py": "def truncate(x):\n    return x[:100]\n",
        "src/deep/b.py": "class Truncator:\n    pass\n",
        "src/view.tsx": "const truncate = 1\n",
        "src/说明.md": "截断 truncate\n",
        "test_a.py": "truncate\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    coder = SimpleNamespace(root=str(tmp_path), abs_root_path=lambda p: str(tmp_path / p))

    def run(regex, file_pattern="", path="."):
        return SearchFilesHandler().execute(
            ToolCall(name="search_files", params={"path": path, "regex": regex, "file_pattern": file_pattern}), coder)

    run.root = tmp_path
    return run


def hits(result):
    lines = result.output.replace("\\", "/").splitlines()
    return sorted(lines[i - 1] for i, line in enumerate(lines) if line == "|----" and i and lines[i - 1]
                  and not lines[i - 1].startswith("|"))


@pytest.mark.parametrize("regex, file_pattern, files", [
    ("truncat|Truncator", "*.py", ["src/a.py", "src/deep/b.py", "test_a.py"]),   # seen live: "No matches"
    ("truncat|Truncator", "", ["src/a.py", "src/deep/b.py", "src/view.tsx", "src/说明.md", "test_a.py"]),
    (r"\[:\d+\]", "*.py", ["src/a.py"]),
    ("Truncat", "", ["src/deep/b.py"]),
    ("(?i)TRUNCAT", "test_*.py", ["test_a.py"]),
    ("truncate", "*.{ts,tsx}", ["src/view.tsx"]),
    ("truncat|Truncator", "**/*.py", ["src/a.py", "src/deep/b.py", "test_a.py"]),
    ("truncate", "!*.py", ["src/view.tsx", "src/说明.md"]),
    ("截断", "*.md", ["src/说明.md"]),
])
def test_what_is_found(search, regex, file_pattern, files):
    result = search(regex, file_pattern)
    assert result.success and hits(result) == files


def test_nothing_found_names_the_filter(search):
    result = search("truncate", "*.java")
    assert result.success and "No matches found for 'truncate' in files matching '*.java'" in result.output


def test_every_match_of_a_file_up_to_the_limit_is_shown(search):
    (search.root / "many.txt").write_text("needle\n" * 120, encoding="utf-8")
    assert search("needle").output.count(": needle") == 120
    (search.root / "many.txt").write_text("needle\n" * 1000, encoding="utf-8")
    output = search("needle").output
    assert output.count(": needle") == 300 and "there may be more" in output


def test_a_broken_regex_is_an_error_not_an_empty_answer(tmp_path):
    coder = SimpleNamespace(root=str(tmp_path), abs_root_path=lambda p: str(tmp_path))
    result = SearchFilesHandler().execute(
        ToolCall(name="search_files", params={"path": ".", "regex": "truncate("}), coder)
    assert not result.success and "Invalid regex" in result.error


def test_the_fallback_says_what_it_left_out(tmp_path, monkeypatch):
    (tmp_path / "big.txt").write_text("needle\n" * 100, encoding="utf-8")
    monkeypatch.setattr(module, "MAX_FILE_BYTES", 10)
    out = search_python(tmp_path)
    assert "No matches found" in out and "1 file(s) over" in out
    monkeypatch.setattr(module, "TIME_LIMIT", -1)
    assert "not every file was searched" in search_python(tmp_path)


def test_ripgrep_output_is_read_as_utf8(tmp_path, monkeypatch):
    seen = {}

    def run(args, **kw):
        seen.update(kw, args=args)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(module.subprocess, "run", run)
    SearchFilesHandler()._search_rg(str(tmp_path), "x", "*.py", str(tmp_path))
    assert seen["encoding"] == "utf-8"
    assert seen["args"][seen["args"].index("--max-count") + 1] == "300"
    assert seen["args"][seen["args"].index("--glob") + 1] == "*.py"
