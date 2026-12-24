"""W1 harness end-to-end — acceptance cases W1-1 … W1-5 (docs/stages/W1.md).

Only the model is scripted (FakeModel).  Tools, the temporary filesystem,
graph routing, the event store and the verification subprocess are the real
implementations, so every assertion observes what actually happened on disk
and in the OS — which file version was checked, what the process exited with,
whether a verification process was spawned at all.  None of them accepts
"the graph entered the verifying phase" as evidence.

Set ``AICODER_W1_EVIDENCE_DIR`` to also write sanitized evidence
(events, file digests, subprocess calls) for each acceptance case.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from unittest.mock import patch

from aicoder.agent_step_store import AgentStepStore
from aicoder.approval import ApprovalController, AutoApprovalSettings
from aicoder.coders.touched_files import TouchedFiles
from aicoder.graph.state import unregister_coder
from aicoder.process_tree import run_tree
from aicoder.runners import register_runner, unregister_runner
from aicoder.runners.cot_agent_runner import CotAgentRunner
from aicoder.tests.conftest import invoke_graph, make_graph_coder, make_tool_call_xml

# The documented default policy: safe commands (the parse-only syntax check)
# are auto-approved, everything else is not.  main.py wires the same
# controller onto the coder; without it nothing would ever be authorized.
DEFAULT_APPROVAL = ApprovalController(AutoApprovalSettings())


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def disk_digest(path: Path) -> str:
    """Digest of what is really on disk (independent of the code under test)."""
    return sha256_bytes(Path(path).read_bytes())


def text_as_written(text: str) -> str:
    """The bytes a text-mode write lands on this OS (newline translation)."""
    return text.replace("\n", os.linesep)


@dataclass
class Turn:
    """One scripted user turn plus everything observable about it."""

    case: str
    root: Path
    result: dict
    events: list[dict] = field(default_factory=list)
    subprocess_records: list[dict] = field(default_factory=list)
    touched: TouchedFiles = field(default_factory=TouchedFiles)

    # -- events ---------------------------------------------------------
    def events_of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e["kind"] == kind]

    def verification_results(self, task_id: str | None = None) -> list[dict]:
        out = []
        for e in self.events_of("verification_result"):
            if task_id is None or e["payload"].get("task_id") == task_id:
                out.append(e["payload"])
        return out

    # -- processes ------------------------------------------------------
    @property
    def subprocess_calls(self) -> list[list[str]]:
        return [list(r["argv"]) for r in self.subprocess_records]

    def calls_containing(self, token: str) -> list[list[str]]:
        return [argv for argv in self.subprocess_calls if token in argv]

    # -- diagnostics ----------------------------------------------------
    def explain(self) -> str:
        """Compact trace used in assertion messages and saved evidence."""
        lines = [
            f"phase={self.result.get('phase')} loop_count={self.result.get('loop_count')}",
            f"ledger={_sanitize(self.touched.snapshot(), self.root)}",
            f"subprocess calls="
            f"{json.dumps(_sanitize(self.subprocess_records, self.root), ensure_ascii=False)}",
        ]
        kinds = [e["kind"] for e in self.events]
        lines.append(f"event kinds={kinds}")
        for e in self.events_of("verification_result"):
            lines.append(f"verification_result {e['iteration']}: "
                         f"{json.dumps(e['payload'], ensure_ascii=False)}")
        return "\n".join(lines)


def _private_tokens(root: Path) -> list[tuple[str, str]]:
    """(private string, replacement) pairs masked out of evidence."""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    pairs = [
        (sys.executable, "<python>"),
        # root first: it lives under the temp dir, which is masked next
        (str(root).replace("\\", "/"), "<root>"),
        (str(root), "<root>"),
        (str(tempfile.gettempdir()), "<tmp>"),
        (str(Path.home()), "<home>"),
    ]
    if len(user) >= 3:
        # pytest names its temp root "pytest-of-<user>"; the bare account
        # name is masked last so nothing else contains it.
        pairs.append((f"pytest-of-{user}", "pytest-of-<user>"))
        pairs.append((user, "<user>"))
    return [(raw, token) for raw, token in pairs if raw]


def _sanitize(obj, root: Path):
    """Strip private paths (user name, machine layout) from evidence."""
    if isinstance(obj, dict):
        return {k: _sanitize(v, root) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v, root) for v in obj]
    if not isinstance(obj, str):
        return obj
    for raw, token in _private_tokens(root):
        obj = obj.replace(raw, token).replace(raw.replace("\\", "/"), token)
    return obj


def run_turn(
    root: Path,
    responses: list[str],
    *,
    case: str = "",
    confirm_answers: list[bool] | None = None,
    approval: ApprovalController = DEFAULT_APPROVAL,
    mode: str = "act",
    task: str = "Please proceed.",
    max_loops: int = 6,
) -> Turn:
    """Run one user turn with a scripted model and the real tool/verify stack."""
    root = Path(root)
    coder = make_graph_coder(
        responses=responses, confirm_answers=confirm_answers, mode=mode, root=str(root),
    )
    coder._approval = approval
    coder.touched = TouchedFiles()
    coder.working_set = None
    coder._symbol_index = None      # else the MagicMock stub answers with zero hits
    session_id = f"w1-e2e-{uuid.uuid4().hex[:10]}"
    coder.session_id = session_id

    # A real runner gives verify_node a real event store (production wiring
    # in agent_app_runner does the same, plus file persistence).
    step_store = AgentStepStore(session_id=session_id)
    runner = CotAgentRunner(
        coder=coder, session_id=session_id, mode=mode,
        tool_registry=coder.tool_registry, step_store=step_store,
    )
    register_runner(session_id, runner)

    records: list[dict] = []

    def recording(real_run, args, *rest, **kwargs):
        argv = list(args) if isinstance(args, (list, tuple)) else [str(args)]
        records.append({
            "argv": argv,
            "shell": kwargs.get("shell", False),
            "cwd": kwargs.get("cwd"),
        })
        return real_run(args, *rest, **kwargs)

    try:
        # The checks, and every `subprocess.run` anywhere during the turn.
        with (patch("aicoder.verification.runner.run_tree", side_effect=partial(recording, run_tree)),
              patch("subprocess.run", side_effect=partial(recording, subprocess.run))):
            result = invoke_graph(coder, task, mode=mode, max_loops=max_loops)
    finally:
        unregister_runner(session_id)
        unregister_coder(session_id)

    events = [
        _sanitize({"iteration": e.iteration, "kind": e.kind, "payload": e.payload}, root)
        for e in step_store.event_store.all_events()
    ]
    # Assertions compare the raw records; private paths are masked only in
    # explain() output and in saved evidence.
    turn = Turn(
        case=case, root=root, result=dict(result), events=events,
        subprocess_records=records, touched=coder.touched,
    )
    _save_evidence(turn)
    return turn


def _save_evidence(turn: Turn) -> None:
    out_dir = os.environ.get("AICODER_W1_EVIDENCE_DIR")
    if not out_dir or not turn.case:
        return
    files: dict[str, dict] = {}
    for p in sorted(turn.root.rglob("*")):
        if p.is_file():
            files[p.relative_to(turn.root).as_posix()] = {
                "sha256": disk_digest(p), "bytes": p.stat().st_size,
            }
    payload = {
        "case": turn.case,
        "phase": turn.result.get("phase"),
        "loop_count": turn.result.get("loop_count"),
        "files": files,
        "ledger": turn.touched.snapshot(),
        "subprocess_calls": _sanitize(turn.subprocess_records, turn.root),
        "verification_events": [
            e for e in turn.events if e["kind"].startswith("verification")
        ],
        "tool_events": [
            e for e in turn.events if e["kind"] in ("tool_call", "tool_result", "tool_error")
        ],
    }
    text = json.dumps(_sanitize(payload, turn.root), ensure_ascii=False, indent=2)
    _assert_no_private_paths(text)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / f"{turn.case}.json").write_text(text, encoding="utf-8")


def _assert_no_private_paths(text: str) -> None:
    """Evidence is published with the stage record; it must not carry the
    user's home, temp, interpreter or account name."""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    needles = [
        p for p in (sys.executable, str(tempfile.gettempdir()), str(Path.home()), user)
        if p and len(p) > 3
    ]
    leaked = [n for n in needles if n in text]
    assert not leaked, f"evidence would leak private paths: {leaked!r}"


def _write(path: str, content: str) -> str:
    return make_tool_call_xml("write_file", path=path, content=content)


def _edit(path: str, search: str, replace: str) -> str:
    return make_tool_call_xml("edit_file", path=path, search=search, replace=replace)


# ---------------------------------------------------------------------------
# W1-1  bad Python in a directory whose name contains a space
# ---------------------------------------------------------------------------


class TestW1_1_BrokenPythonInSpacedDirectory:
    def test_syntax_check_really_fails_and_names_the_file(self, tmp_path):
        root = tmp_path / "work space"       # the space is the point
        root.mkdir()
        turn = run_turn(
            root,
            ["Writing bad.py.\n" + _write("bad.py", "def x(:"), "Done."],
            case="W1-1", confirm_answers=[True],
        )

        bad = root / "bad.py"
        assert bad.read_text(encoding="utf-8") == "def x(:", "write must succeed first"

        syntax = turn.verification_results("syntax_check")
        assert len(syntax) == 1, (
            "a real write of broken Python must produce exactly one syntax_check "
            "result.\n" + turn.explain()
        )
        r = syntax[0]
        assert r["status"] == "failed", turn.explain()
        assert r["exit_code"] not in (0, None), "must be the real py_compile exit code"
        assert "SyntaxError" in (r.get("output_preview") or ""), "must carry the failure reason"
        assert r["files"] == {"bad.py": disk_digest(bad)}, "must name the file AND its version"

        calls = turn.calls_containing("py_compile")
        assert len(calls) == 1, turn.explain()
        # One argv element per path — a shell command string would split here.
        assert calls[0] == [sys.executable, "-m", "py_compile", "bad.py"]
        shells = [rec["shell"] for rec in turn.subprocess_records if "py_compile" in rec["argv"]]
        assert shells == [False]
        assert not (root / "__pycache__").exists(), "verification must not dirty the workspace"


# ---------------------------------------------------------------------------
# W1-2  edit breaks a valid function, a later edit fixes it
# ---------------------------------------------------------------------------


class TestW1_2_EachFileVersionGetsItsOwnResult:
    def test_broken_version_fails_fixed_version_passes(self, tmp_path):
        original = "def add(a, b):\n    return a + b\n"
        broken = "def add(a, b):\n    return a + (\n"
        calc = tmp_path / "calc.py"
        calc.write_text(original, encoding="utf-8")

        turn = run_turn(
            tmp_path,
            [
                "Breaking it.\n" + _edit("calc.py", "return a + b", "return a + ("),
                "Fixing it.\n" + _edit("calc.py", "return a + (", "return a + b"),
                "Fixed.",
            ],
            case="W1-2", confirm_answers=[True, True],
        )

        assert calc.read_text(encoding="utf-8") == original
        results = turn.verification_results("syntax_check")
        assert [r["status"] for r in results] == ["failed", "passed"], turn.explain()

        bad_version = sha256_bytes(text_as_written(broken).encode("utf-8"))
        good_version = sha256_bytes(text_as_written(original).encode("utf-8"))
        assert bad_version != good_version
        assert results[0]["files"] == {"calc.py": bad_version}
        assert results[1]["files"] == {"calc.py": good_version}
        assert results[0]["exit_code"] not in (0, None)
        assert results[1]["exit_code"] == 0
        assert not results[1].get("reused"), "the fixed version must be checked, not inherited"
        assert len(turn.calls_containing("py_compile")) == 2, turn.explain()

    def test_identical_version_is_not_checked_twice(self, tmp_path):
        """Dedup is by file version: a version seen before is reused, a new one never."""
        source = "def add(a, b):\n    return a + b\n"
        calc = tmp_path / "calc.py"
        calc.write_text(source, encoding="utf-8")
        turn = run_turn(
            tmp_path,
            [
                "Breaking.\n" + _edit("calc.py", "return a + b", "return a + ("),
                "Fixing.\n" + _edit("calc.py", "return a + (", "return a + b"),
                "Breaking again.\n" + _edit("calc.py", "return a + b", "return a + ("),
                "Leaving it.",
            ],
            case="W1-2-dedup", confirm_answers=[True, True, True],
        )
        results = turn.verification_results("syntax_check")
        assert [r["status"] for r in results] == ["failed", "passed", "failed"], turn.explain()
        assert [bool(r.get("reused")) for r in results] == [False, False, True]
        assert len(turn.calls_containing("py_compile")) == 2, turn.explain()


# ---------------------------------------------------------------------------
# W1-3  no real change -> no change recorded, no verification
# ---------------------------------------------------------------------------


class TestW1_3_NoRealChangeMeansNoVerification:
    def test_symbol_lookup_alone(self, tmp_path):
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        # find_symbol's parameter is literally named `name`, which collides
        # with make_tool_call_xml's first argument — build the XML directly.
        lookup = "<find_symbol><name>add</name></find_symbol>"
        turn = run_turn(
            tmp_path, ["Looking.\n" + lookup, "Found it."], case="W1-3-lookup",
        )

        # The lookup really hit a .py file …
        hit = [e for e in turn.events_of("tool_result") if "calc.py" in json.dumps(e["payload"])]
        assert hit, turn.explain()
        # … and still recorded no change and spawned no verification.
        assert len(turn.touched) == 0, turn.explain()
        assert turn.subprocess_calls == [], turn.explain()
        assert turn.events_of("verification_started") == []
        assert turn.verification_results() == []

    def test_rewriting_identical_content(self, tmp_path):
        source = "def add(a, b):\n    return a + b\n"
        calc = tmp_path / "calc.py"
        calc.write_text(source, encoding="utf-8")
        turn = run_turn(
            tmp_path,
            ["Rewriting.\n" + _write("calc.py", source), "Done."],
            case="W1-3-identical", confirm_answers=[True],
        )
        assert calc.read_text(encoding="utf-8") == source
        assert len(turn.touched) == 0, "same content is not a change"
        assert turn.subprocess_calls == [], turn.explain()
        assert turn.verification_results() == []

    def test_second_identical_write_adds_nothing(self, tmp_path):
        source = "def add(a, b):\n    return a + b\n"
        turn = run_turn(
            tmp_path,
            [
                "Creating.\n" + _write("calc.py", source),
                "Rewriting.\n" + _write("calc.py", source),
                "Done.",
            ],
            case="W1-3-twice", confirm_answers=[True, True],
        )
        # First write = one real change (checked once); the identical second
        # write adds no change and triggers no check.
        assert turn.touched.all() == ["calc.py"]
        assert len(turn.calls_containing("py_compile")) == 1, turn.explain()
        assert len(turn.verification_results("syntax_check")) == 1


# ---------------------------------------------------------------------------
# W1-4  rejections leave no pass evidence
# ---------------------------------------------------------------------------


class TestW1_4_RejectionsLeaveNoEvidence:
    def test_rejected_write_leaves_the_file_untouched(self, tmp_path):
        turn = run_turn(
            tmp_path,
            ["Writing bad.py.\n" + _write("bad.py", "def x(:"), "Understood."],
            case="W1-4-rejected-write", confirm_answers=[False],
        )
        assert not (tmp_path / "bad.py").exists()
        assert len(turn.touched) == 0
        assert turn.subprocess_calls == [], turn.explain()
        assert turn.verification_results() == []
        assert turn.result.get("phase") == "done"

    def test_refused_verification_command_spawns_no_process(self, tmp_path):
        """The user's policy does not auto-approve the check -> nothing runs,
        the file stays, and no result claims a pass."""
        no_auto = ApprovalController(AutoApprovalSettings(execute_safe_cmds=False))
        turn = run_turn(
            tmp_path,
            ["Writing bad.py.\n" + _write("bad.py", "def x(:"), "Done."],
            case="W1-4-refused-check", confirm_answers=[True], approval=no_auto,
        )

        bad = tmp_path / "bad.py"
        assert bad.read_text(encoding="utf-8") == "def x(:", "the approved write is kept"
        assert turn.subprocess_calls == [], turn.explain()

        syntax = turn.verification_results("syntax_check")
        assert len(syntax) == 1, turn.explain()
        assert syntax[0]["status"] == "skipped"
        assert syntax[0]["reason"] == "not_authorized"
        assert syntax[0]["files"] == {"bad.py": disk_digest(bad)}
        assert syntax[0]["exit_code"] is None
        assert not [r for r in turn.verification_results() if r["status"] == "passed"]
        # … and the model is actually told, instead of reading "OK".
        delivered = [
            m for m in turn.result.get("messages", [])
            if m.get("role") == "user" and "NOT verified" in str(m.get("content", ""))
        ]
        assert delivered, turn.explain()


# ---------------------------------------------------------------------------
# W1-5  same file name in two directories
# ---------------------------------------------------------------------------


class TestW1_5_SameNameDifferentDirectories:
    def test_only_the_edited_path_is_recorded_and_checked(self, tmp_path):
        for d in ("a", "b"):
            (tmp_path / d).mkdir()
            (tmp_path / d / "config.py").write_text("VALUE = 1\n", encoding="utf-8")

        turn = run_turn(
            tmp_path,
            ["Editing.\n" + _edit("b/config.py", "VALUE = 1", "VALUE = 2"), "Done."],
            case="W1-5", confirm_answers=[True],
        )

        assert turn.touched.all() == ["b/config.py"], turn.explain()
        results = turn.verification_results("syntax_check")
        assert [r["files"] for r in results] == [
            {"b/config.py": disk_digest(tmp_path / "b" / "config.py")},
        ], turn.explain()
        assert turn.calls_containing("py_compile") == [
            [sys.executable, "-m", "py_compile", "b/config.py"],
        ], turn.explain()
        assert (tmp_path / "a" / "config.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert (tmp_path / "b" / "config.py").read_text(encoding="utf-8") == "VALUE = 2\n"
