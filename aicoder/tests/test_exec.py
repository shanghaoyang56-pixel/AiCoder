"""``aicoder exec`` — the contract of the non-interactive entry (W6 / H16).

The cases of W6-1 (docs/stages/W6.md) run the real command in a real process:
``python -m aicoder exec --json …`` in a temporary workspace, with a scripted
model (``aicoder/scripted.py``) and no key.  What is checked is what came out
of the process — the exit code, every line of standard output, standard
error, the files — never that some method ran.

    success        exit 0, the last line is the one ``run_finished``
    failure        a run that claims completion without changing anything
                   is ``failed``, exit 1
    approval       an operation nobody can approve -> ``blocked``, exit 3
    unverified     a shell command changed files -> no success, exit 4
    budget         the budget stopped the run, exit 5
    interrupted    the process ends hard: no terminal state, exit 137 —
                   and ``--resume-task`` continues the task in a new stream
    stop file      (W7) ``--stop-file``: the file's existence is the request;
                   the run ends ``cancelled`` at its next safe point, exit 6
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from aicoder.events.types import AgentEventRecord
from aicoder.exec_io import ENVELOPE_FIELDS, EXIT_CODES, ExecIO, exit_code_for, read_exec_output
from aicoder.exec_runner import approval_for, parse_budget
from aicoder.harness.result import RunResult
from aicoder.scripted import SCRIPT_ENDED, ScriptedModel, forbid_provider_calls, load_script, say, write_script
from aicoder.tests.run_harness import git, init_git

REPO = Path(__file__).resolve().parents[2]
PY = sys.executable

DIVIDER_BROKEN = "def divide(a, b):\n    return a / b\n"
DIVIDER_FIXED = (
    "def divide(a, b):\n"
    "    if b == 0:\n"
    "        raise ValueError('b must not be zero')\n"
    "    return a / b\n"
)
GOAL = "divider.py 的 divide(a, b) 没有参数校验：b 为 0 时抛出 ValueError('b must not be zero')。"
FIX = [say("Fixing divider.py.", ("write_file", {"path": "divider.py", "content": DIVIDER_FIXED})), say("Done.")]
#: Says it is done and changes nothing.
CLAIM_ONLY = [say("Done. divider.py is fixed.")]
SHELL_WRITE = [say("Writing.", ("run_shell", {"command": "echo started > made.txt"})), say("Done.")]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def workspace(tmp_path: Path, name: str, files: dict[str, str] | None = None) -> Path:
    root = tmp_path / name
    root.mkdir()
    for rel, content in (files or {"divider.py": DIVIDER_BROKEN}).items():
        Path(root, rel).parent.mkdir(parents=True, exist_ok=True)
        Path(root, rel).write_text(content, encoding="utf-8", newline="")
    return root


def isolated_env(root: Path) -> dict[str, str]:
    """No key, no fault point, no user settings: ``~`` is the workspace."""
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("_API_KEY") and k not in ("AICODER_FAULT", "AICODER_LANGGRAPH_CHECKPOINT")}
    home = root / ".home"
    home.mkdir(exist_ok=True)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", HOME=str(home), USERPROFILE=str(home))
    return env


def exec_run(root: Path, *args: str, script: list | None = None,
             env_extra: dict | None = None) -> subprocess.CompletedProcess:
    argv = [PY, "-m", "aicoder", "exec", "--json", *args]
    if script is not None:
        write_script(root / "turns.json", script)
        argv += ["--script", str(root / "turns.json")]
    argv.append(GOAL)
    return subprocess.run(argv, cwd=str(root), capture_output=True, encoding="utf-8", errors="replace",
                          env={**isolated_env(root), **(env_extra or {})}, timeout=300)


WAIT_SECONDS = 3
#: A run with a pause in the middle: a write, a command that waits, a second
#: write.  Whatever stops the run is judged by ``b.txt``.
SLOW = [
    say("Writing a.txt.", ("write_file", {"path": "a.txt", "content": "first\n"})),
    say("Waiting.", ("run_shell", {"command": f'"{PY}" -c "import time; time.sleep({WAIT_SECONDS})"'})),
    say("Writing b.txt.", ("write_file", {"path": "b.txt", "content": "second\n"})),
    say("Done."),
]


def exec_run_until(root: Path, script: list, act, *args: str) -> subprocess.CompletedProcess:
    """Run *script* and call ``act(process)`` once the waiting command has
    started (the ``op_started`` after the ``run_shell`` call), then let the
    process end.  The result reads like ``exec_run``'s."""
    argv = [PY, "-m", "aicoder", "exec", "--json", *args]
    write_script(root / "turns.json", script)
    argv += ["--script", str(root / "turns.json"), GOAL]
    process = subprocess.Popen(argv, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               encoding="utf-8", errors="replace", env=isolated_env(root))
    consumed = []
    for line in process.stdout:
        consumed.append(line)
        event = json.loads(line) if line.startswith("{") else {}
        if event.get("kind") == "op_started" and "run_shell" in json.dumps(event["payload"]):
            act(process)
            break
    rest = process.communicate(timeout=300)
    return subprocess.CompletedProcess(process.args, process.returncode, "".join(consumed) + rest[0], rest[1])


def divider(root: Path) -> str:
    return (root / "divider.py").read_text(encoding="utf-8")


def session_events(root: Path) -> list[dict]:
    events = []
    for log in sorted((root / ".aicoder" / "events").glob("*.jsonl")):
        events += [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    return events


def assert_contract(proc: subprocess.CompletedProcess, status: str, code: int):
    """W6-1: line by line parseable, logs only on stderr, exactly one
    terminal state, and the exit code is the status."""
    stream = read_exec_output(proc.stdout)
    assert stream.problems == [], stream.problems
    assert proc.stdout.strip(), "no events on stdout"
    kinds = [e["kind"] for e in stream.events]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert kinds.count("run_finished") == 1
    assert len({e["run_id"] for e in stream.events}) == 1
    assert len({e["task_id"] for e in stream.events}) == 1
    assert all(set(e) == set(ENVELOPE_FIELDS) for e in stream.events)
    assert stream.status == status
    assert proc.returncode == code == exit_code_for(status)
    assert (code == 0) == (status == "succeeded")
    assert not any(line.startswith('{"schema_version"') for line in proc.stderr.splitlines()), "an event on stderr"
    return stream


def io_strings() -> tuple[io.StringIO, io.StringIO]:
    return io.StringIO(), io.StringIO()


def line(seq: int, kind: str, payload: dict | None = None, run_id: str = "run-1") -> str:
    return json.dumps({"schema_version": 1, "task_id": "task-1", "run_id": run_id, "seq": seq, "kind": kind,
                       "payload": payload or {}})


# ---------------------------------------------------------------------------
# W6-1 through the real command
# ---------------------------------------------------------------------------


class TestExecContract:
    def test_success_exits_zero_with_one_terminal_state(self, tmp_path):
        root = workspace(tmp_path, "ok")
        proc = exec_run(root, "--approve", "edit", script=FIX)
        stream = assert_contract(proc, "succeeded", 0)
        result = stream.terminal["payload"]
        assert result["finish_reason"] == "checks_passed"
        assert list(result["changed_files"]) == ["divider.py"]
        assert result["changed_files"]["divider.py"] == hashlib.sha256((root / "divider.py").read_bytes()).hexdigest()
        assert [c["task_id"] for c in result["checks"]] == ["syntax_check"]
        assert divider(root) == DIVIDER_FIXED
        assert proc.stderr.strip(), "the diagnostics are missing"
        assert "nobody to ask" not in proc.stderr

    def test_false_completion_is_a_failure(self, tmp_path):
        root = workspace(tmp_path, "claim")
        proc = exec_run(root, "--approve", "edit", script=CLAIM_ONLY)
        stream = assert_contract(proc, "failed", 1)
        result = stream.terminal["payload"]
        assert result["finish_reason"] == "requirement_unmet" and result["changed_files"] == {}
        assert divider(root) == DIVIDER_BROKEN
        # what the model claimed is in the stream — the status does not follow it
        assert any("divider.py is fixed" in json.dumps(e, ensure_ascii=False) for e in stream.events)

    def test_missing_approval_is_blocked(self, tmp_path):
        root = workspace(tmp_path, "ask")
        proc = exec_run(root, script=FIX)  # the default tier approves nothing
        stream = assert_contract(proc, "blocked", 3)
        result = stream.terminal["payload"]
        assert result["finish_reason"] == "approval_unavailable"
        assert [(r["by"], r["tool_name"]) for r in result["rejected"]] == [("unattended", "write_file")]
        assert "No approval: this run has nobody to ask." in result["reason"]
        assert [s["code"] for s in stream.of("tool_skipped")] == ["approval_unavailable"]
        assert divider(root) == DIVIDER_BROKEN
        assert "nobody to ask" in proc.stderr

    def test_a_shell_change_git_shows_is_judged_like_any_other(self, tmp_path):
        root = workspace(tmp_path, "shell")
        git(root, "init", "-q")  # what a shell command changed is seen through git (W5)
        proc = exec_run(root, "--approve", "edit", script=SHELL_WRITE)
        stream = assert_contract(proc, "succeeded", 0)
        assert stream.terminal["payload"]["finish_reason"] == "documents_only"
        assert stream.terminal["payload"]["unseen_commands"] == 1
        assert (root / "made.txt").is_file()

    def test_shell_change_scope_is_unverified(self, tmp_path):
        root = workspace(tmp_path, "shell-delete")
        git(root, "init", "-q")
        (root / "gone.txt").write_text("x\n", encoding="utf-8")
        script = [say("Writing.", ("run_shell", {"command": "echo started > made.txt"})),
                  say("Deleting.", ("run_shell", {"command": f'"{sys.executable}" -c "import os; os.remove(\'gone.txt\')"'})),
                  say("Done.")]
        proc = exec_run(root, "--approve", "edit", script=script)
        stream = assert_contract(proc, "unverified", 4)
        assert stream.terminal["payload"]["finish_reason"] == "unknown_change_scope"
        assert stream.terminal["payload"]["unresolved_changes"] == 1

    def test_budget_exhausted(self, tmp_path):
        root = workspace(tmp_path, "budget")
        proc = exec_run(root, "--approve", "edit", "--budget", "max_model_calls=1", script=FIX)
        stream = assert_contract(proc, "budget_exhausted", 5)
        assert stream.terminal["payload"]["finish_reason"] == "loops_exhausted"
        # the write landed, but the model never got to say it was done
        assert divider(root) == DIVIDER_FIXED

    def test_a_zero_tool_budget_refuses_every_call(self, tmp_path):
        root = workspace(tmp_path, "zero")
        proc = exec_run(root, "--approve", "edit", "--budget", "max_tool_calls=0", script=FIX)
        stream = assert_contract(proc, "budget_exhausted", 5)
        assert stream.terminal["payload"]["finish_reason"] == "tool_calls_exhausted"
        assert divider(root) == DIVIDER_BROKEN

    def test_interrupted_process_has_no_terminal_state(self, tmp_path):
        root = workspace(tmp_path, "crash")
        proc = exec_run(root, "--approve", "edit", script=FIX, env_extra={"AICODER_FAULT": "w5_after_write"})
        stream = read_exec_output(proc.stdout)
        assert proc.returncode == 137
        assert stream.interrupted and stream.status == "interrupted" and stream.terminal is None
        assert "run_finished" not in [e["kind"] for e in stream.events]
        assert [e["seq"] for e in stream.events] == list(range(1, len(stream.events) + 1)), "what was written is whole"
        assert stream.of("op_started"), "the start of the write was on its way out"
        assert divider(root) == DIVIDER_FIXED  # the bytes landed; nobody recorded it
        assert stream.run_id

    def test_resume_task_continues_in_a_new_stream(self, tmp_path):
        root = workspace(tmp_path, "resume")
        first = read_exec_output(exec_run(root, "--approve", "edit", script=FIX,
                                          env_extra={"AICODER_FAULT": "w5_after_write"}).stdout)
        assert first.interrupted
        proc = exec_run(root, "--approve", "edit", "--resume-task", first.run_id, script=[say("Done.")])
        stream = assert_contract(proc, "succeeded", 0)
        assert stream.of("run_started")[0]["resumed_from"] == first.run_id
        assert stream.run_id and stream.run_id != first.run_id
        assert stream.events[0]["seq"] > len(first.events), "the session log continues its numbering"
        assert divider(root) == DIVIDER_FIXED
        # the session log holds both terminal records; the stream of the
        # continuing attempt holds exactly its own
        finished = [e["payload"]["run_id"] for e in session_events(root) if e["kind"] == "run_finished"]
        assert sorted(finished) == sorted([first.run_id, stream.run_id])

    def test_unknown_arguments_are_an_error_not_another_output(self, tmp_path):
        root = workspace(tmp_path, "usage")
        for args in (("--jsonn",), ("--approve", "everything"), ("--require", "no_such_check"),
                     ("--budget", "max_repairs=x"), ("--bogus",)):
            proc = exec_run(root, *args, script=FIX)
            assert (proc.returncode, proc.stdout) == (EXIT_CODES["usage"], ""), args
            assert proc.stderr.strip(), args

    def test_no_goal_or_no_key_is_usage(self, tmp_path):
        root = workspace(tmp_path, "nokey")
        env = isolated_env(root)
        goals = (GOAL, "")  # a task without a key; no task at all
        for goal in goals:
            proc = subprocess.run([PY, "-m", "aicoder", "exec", "--json", goal], cwd=str(root), capture_output=True,
                                  encoding="utf-8", errors="replace", env=env, timeout=120)
            assert (proc.returncode, proc.stdout) == (EXIT_CODES["usage"], ""), goal
        assert "no API key" in subprocess.run(
            [PY, "-m", "aicoder", "exec", "--json", GOAL], cwd=str(root), capture_output=True, encoding="utf-8",
            errors="replace", env=env, timeout=120).stderr

    def test_without_json_a_summary_for_humans(self, tmp_path):
        root = workspace(tmp_path, "human")
        write_script(root / "turns.json", FIX)
        proc = subprocess.run([PY, "-m", "aicoder", "exec", "--approve", "edit", "--script", str(root / "turns.json"), GOAL],
                              cwd=str(root), capture_output=True, encoding="utf-8", errors="replace",
                              env=isolated_env(root), timeout=300)
        assert proc.returncode == 0
        assert "[run] succeeded" in proc.stdout and "exit: 0 (succeeded)" in proc.stdout
        assert '{"schema_version"' not in proc.stdout


# ---------------------------------------------------------------------------
# W7 / H20: the stop file — how the task service asks a worker to stop
# ---------------------------------------------------------------------------


class TestStopFile:
    """``--stop-file``: the file's existence is the request; the run ends
    ``cancelled`` at its next safe point, with a terminal state like any
    other, and nothing is interrupted in the middle of a tool call."""

    def test_the_file_ends_the_run_cancelled_at_the_next_safe_point(self, tmp_path):
        root = workspace(tmp_path, "stop")
        stop = tmp_path / "control" / "t.stop"
        stop.parent.mkdir()

        def ask(process):
            assert not (root / "b.txt").exists()
            stop.write_text("stop")

        proc = exec_run_until(root, SLOW, ask, "--approve", "edit", "--stop-file", str(stop))
        stream = assert_contract(proc, "cancelled", 6)
        assert stream.terminal["payload"]["finish_reason"] == "user_cancelled"
        # the pause ran to its end; the second write — the next safe point — never happened
        assert (root / "a.txt").read_text(encoding="utf-8") == "first\n"
        assert not (root / "b.txt").exists()
        assert not [call for call in stream.of("tool_call") if "b.txt" in json.dumps(call)]
        assert "stop requested" in proc.stderr
        assert stop.read_text(encoding="utf-8") == "stop"  # the request stays; the caller removes it

    @pytest.mark.parametrize("slow_from", ["before the edit", "after the edit"])
    def test_a_check_at_work_ends_with_the_run(self, tmp_path, slow_from):
        """The baseline run of the tests, and the one after the change."""
        root = workspace(tmp_path, "check")
        (root / "test_divider.py").write_text(
            "import pathlib, time\nimport divider\n\n\ndef test_slow():\n"
            "    changed = pathlib.Path('divider.py').read_text() != " + repr(DIVIDER_BROKEN) + "\n"
            f"    if changed is {slow_from == 'after the edit'}:\n"
            "        pathlib.Path('up').touch()\n        time.sleep(60)\n", encoding="utf-8")
        stop = tmp_path / "t.stop"

        def ask():
            deadline = time.monotonic() + 40
            while not (root / "up").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            stop.write_text("stop")

        asking = threading.Thread(target=ask, daemon=True)
        asking.start()
        started = time.monotonic()
        proc = exec_run(root, "--approve", "edit", "--require", "test_subset", "--stop-file", str(stop), script=FIX)
        stream = assert_contract(proc, "cancelled", 6)
        assert (root / "up").exists() and time.monotonic() - started < 50
        assert stream.terminal["payload"]["finish_reason"] == "user_cancelled"
        assert (divider(root) == DIVIDER_BROKEN) is (slow_from == "before the edit")

    def test_a_file_that_is_already_there_cancels_before_any_tool_runs(self, tmp_path):
        root = workspace(tmp_path, "early")
        stop = tmp_path / "control" / "t.stop"
        stop.parent.mkdir()
        stop.write_text("stop")
        proc = exec_run(root, "--approve", "edit", "--stop-file", str(stop), script=FIX)
        stream = assert_contract(proc, "cancelled", 6)
        assert stream.terminal["payload"]["finish_reason"] == "user_cancelled"
        assert stream.of("run_started") and not stream.of("model_call") and not stream.of("tool_call")
        assert divider(root) == DIVIDER_BROKEN

    def test_a_path_without_a_directory_is_a_usage_error(self, tmp_path):
        root = workspace(tmp_path, "nostop")
        for bad in (tmp_path / "no-such-dir" / "t.stop", tmp_path):
            proc = exec_run(root, "--approve", "edit", "--stop-file", str(bad), script=FIX)
            assert (proc.returncode, proc.stdout) == (EXIT_CODES["usage"], ""), bad
            assert "--stop-file" in proc.stderr

    def test_the_flag_is_the_file_and_nothing_else(self, tmp_path):
        stop = tmp_path / "t.stop"
        io = ExecIO(stop_file=stop)
        assert io.cancel_requested is False
        stop.write_text("stop")
        assert io.cancel_requested is True
        stop.unlink()
        assert io.cancel_requested is False
        assert ExecIO().cancel_requested is False  # an IO without a stop file can not be stopped from outside


# ---------------------------------------------------------------------------
# the reader
# ---------------------------------------------------------------------------


class TestReader:
    def test_a_good_stream(self):
        text = "\n".join([line(1, "run_started"), line(2, "model_call"),
                          line(3, "run_finished", {"status": "succeeded"})]) + "\n"
        stream = read_exec_output(text)
        assert stream.problems == [] and stream.status == "succeeded" and not stream.interrupted
        assert stream.result().status == "succeeded"
        assert (stream.run_id, stream.task_id) == ("run-1", "task-1")
        assert stream.of("model_call") == [{}]

    def test_no_terminal_state_means_interrupted(self):
        stream = read_exec_output(line(1, "run_started") + "\n" + line(2, "tool_call") + "\n")
        assert stream.interrupted and stream.status == "interrupted" and stream.result() is None
        assert stream.problems == []  # not a broken stream: a run that is not over

    def test_broken_streams_are_named(self):
        two = read_exec_output("\n".join([line(1, "run_started"), line(2, "run_finished", {"status": "failed"}),
                                          line(3, "run_finished", {"status": "succeeded"})]))
        assert "2 terminal states" in two.problems
        not_last = read_exec_output("\n".join([line(1, "run_started"), line(2, "run_finished", {"status": "failed"}),
                                               line(3, "model_call")]))
        assert "a terminal state is not the last line" in not_last.problems
        assert "first line is model_call, not run_started" in read_exec_output(line(1, "model_call")).problems
        extra = json.dumps({"schema_version": 1, "task_id": "", "run_id": "r", "seq": 1, "kind": "run_started",
                            "payload": {}, "extra": 1})
        assert any(p.startswith("line 1: fields") for p in read_exec_output(extra).problems)
        assert any("not JSON" in p for p in read_exec_output("AiCoder v0.10.0\n" + line(1, "run_started")).problems)
        assert "line 2: seq 3 does not follow 1" in read_exec_output("\n".join([line(1, "run_started"), line(3, "x")])).problems
        mixed = read_exec_output("\n".join([line(1, "run_started"), line(2, "x", run_id="run-2")]))
        assert "line 2: run_id changed" in mixed.problems
        assert read_exec_output("").problems == ["no events"]

    def test_exit_codes(self):
        assert exit_code_for("succeeded") == 0
        codes = [exit_code_for(status) for status in ("failed", "blocked", "unverified", "budget_exhausted", "cancelled")]
        assert all(codes) and len(set(codes)) == 5
        assert exit_code_for("something-new") == 1
        assert [name for name, code in EXIT_CODES.items() if code == 0] == ["succeeded"]
        assert EXIT_CODES["usage"] == 2


# ---------------------------------------------------------------------------
# the IO
# ---------------------------------------------------------------------------


class TestIO:
    def test_every_event_is_a_line_and_the_terminal_is_written_once(self):
        out, err = io_strings()
        io = ExecIO(out=out, err=err)

        def record(seq: int, kind: str, payload: dict, run_id: str = "run-9") -> AgentEventRecord:
            return AgentEventRecord(event_id=f"e{seq}", session_id="s", iteration=0, kind=kind, payload=payload,
                                    run_id=run_id, seq=seq)

        io.on_event(record(1, "run_started", {"run_id": "run-9", "task_id": "t"}))
        io.on_event(record(2, "verification_result", {"task_id": "syntax_check", "status": "passed"}))
        first = io.ensure_terminal(RunResult(run_id="run-9", status="failed", task_id="t"))
        assert first is not None
        assert io.ensure_terminal(RunResult(run_id="run-9", status="failed", task_id="t")) is None
        stream = read_exec_output(out.getvalue())
        assert stream.problems == [] and stream.status == "failed"
        assert [e["seq"] for e in stream.events] == [1, 2, 3]
        assert {e["task_id"] for e in stream.events} == {"t"}, "a check's task_id is not the run's"
        assert set(first) == set(ENVELOPE_FIELDS)
        assert out.getvalue().isascii(), "the stream is ASCII-safe whatever the pipe's encoding"
        assert err.getvalue() == ""

    def test_the_stream_starts_at_run_started(self):
        out, _ = io_strings()
        io = ExecIO(out=out)
        closing = AgentEventRecord(event_id="e1", session_id="s", iteration=-1, kind="run_finished",
                                   payload={"run_id": "run-old", "status": "failed"}, run_id="run-old", seq=9)
        assert io.on_event(closing) is None
        started = io.on_event(AgentEventRecord(event_id="e2", session_id="s", iteration=-1, kind="run_started",
                                               payload={"run_id": "run-9", "task_id": "t"}, run_id="run-9", seq=10))
        assert started["seq"] == 10 and io.withheld == ["run_finished (run-old)"]
        assert [json.loads(l)["kind"] for l in out.getvalue().splitlines()] == ["run_started"]

    def test_logs_go_to_stderr_and_questions_are_refused(self):
        out, err = io_strings()
        io = ExecIO(out=out, err=err)
        io.tool_output("Updated a.py")
        io.tool_error("broken")
        io.tool_warning("careful")
        io.print_streaming("streamed")
        io.print_assistant_output("Done.")
        assert io.confirm_ask("Allow this edit?") is False
        assert io.approval_request("Allow this edit?", diff="") is False
        assert io.request_structured_approval("tool", "write_file a.py", "") is False
        assert out.getvalue() == ""
        log = err.getvalue()
        assert "Updated a.py" in log and "Error: broken" in log and "Warning: careful" in log and "Done." in log
        assert "streamed" not in log  # the step events show the text once
        assert io.approvals_denied == ["Allow this edit?", "Allow this edit?", "write_file a.py"]
        assert "nobody to ask" in log

    def test_unattended_run_is_blocked_and_says_why(self, tmp_path):
        from aicoder.tests import run_harness as h
        from aicoder.tests.conftest import FakeIO

        class NoUser(FakeIO):
            unattended = True

        root = tmp_path / "ws"
        root.mkdir()
        coder = h.make_coder(root, ["Writing.\n" + h.write("notes.txt", "line\n"), "Done."], io=NoUser())
        result = h.run(coder, "create notes.txt")
        assert (result.status, result.finish_reason) == ("blocked", "approval_unavailable")
        assert [(r["by"], r["tool_name"]) for r in result.rejected] == [("unattended", "write_file")]
        assert not (root / "notes.txt").exists()

    def test_a_user_refusal_keeps_its_own_reason(self, tmp_path):
        from aicoder.tests import run_harness as h

        root = tmp_path / "ws"
        root.mkdir()
        result = h.run(h.make_coder(root, ["Writing.\n" + h.write("notes.txt", "line\n"), "Done."]), "create notes.txt")
        assert (result.status, result.finish_reason) == ("blocked", "key_operation_rejected")
        assert [r["by"] for r in result.rejected] == ["user"]


class TestTiersAndBudget:
    def test_the_command_line_decides_even_over_a_saved_yolo(self):
        from aicoder.approval import AutoApprovalSettings

        saved = AutoApprovalSettings(yolo=True, edit_files=True, execute_all_cmds=True, blocklist=["^secrets/"])
        ask = approval_for("ask", saved).settings
        assert not ask.yolo and not ask.edit_files and not ask.execute_all_cmds and not ask.auto_approve_all
        assert ask.blocklist == ["^secrets/"]  # the guards are the user's
        edit = approval_for("edit", AutoApprovalSettings()).settings
        assert edit.edit_files and edit.execute_all_cmds and not edit.yolo and edit.block_dangerous_cmds
        assert approval_for("yolo", AutoApprovalSettings()).settings.yolo
        with pytest.raises(ValueError):
            approval_for("everything")

    def test_budget_overrides(self):
        from aicoder.harness.budget import RunBudget

        assert parse_budget([], RunBudget()).effective() == RunBudget().effective()
        assert parse_budget(["max_repairs=0", "max_seconds=120.5"], RunBudget()).effective() == {
            **RunBudget().effective(), "max_repairs": 0, "max_seconds": 120.5}
        assert parse_budget(["max_seconds=none"], RunBudget()).max_seconds is None
        for bad in (["max_repairs"], ["nope=1"], ["max_repairs=x"], ["max_model_calls=0"]):
            with pytest.raises(ValueError):
                parse_budget(bad, RunBudget())


class TestScriptedModel:
    def test_turns_are_played_back_the_way_a_provider_streams_them(self):
        from aicoder.runners.function_calling_agent_runner import FunctionCallingAgentRunner
        from aicoder.tests.conftest import make_graph_coder

        coder = make_graph_coder(responses=[], root=str(REPO))
        model = ScriptedModel(FIX)
        runner = FunctionCallingAgentRunner(coder=coder, session_id="s", mode="act",
                                            tool_registry=coder.tool_registry, step_store=None, model=model)
        content, calls = runner._stream_completion(
            {"stream": True, "messages": [{"role": "user", "content": "go"}]}, coder.io)
        assert content == "Fixing divider.py."
        assert [(c["function"]["name"], json.loads(c["function"]["arguments"])["path"]) for c in calls] == [
            ("write_file", "divider.py")]
        assert runner._stream_completion({"stream": True, "messages": []}, coder.io) == ("Done.", None)
        assert runner._stream_completion({"stream": True, "messages": []}, coder.io) == (SCRIPT_ENDED, None)
        assert model.calls == 3 and model.turns_left == 0

    def test_non_streaming_answer_and_the_text_protocol(self):
        response = ScriptedModel([say("hi", ("read_file", {"path": "a.py"}))]).complete(stream=False, messages=[])
        message = response.choices[0].message
        assert message.content == "hi" and message.tool_calls[0].function.name == "read_file"
        chunk = next(ScriptedModel([say("look", ("read_file", {"path": "a.py"}))]).send_completion([], stream=True))
        assert "<read_file><path>a.py</path></read_file>" in chunk.choices[0].delta.content
        model = ScriptedModel([])
        assert model.simple_send([]) == SCRIPT_ENDED
        assert model.max_input_tokens > 0 and model.token_count("abcd" * 10) == 10

    def test_a_scripted_run_cannot_reach_a_provider(self):
        import sys

        was_loaded = "litellm" in sys.modules
        restore = forbid_provider_calls()
        try:
            assert ("litellm" in sys.modules) == was_loaded, "the guard itself must not load litellm"
            with pytest.raises(RuntimeError, match="does not call a model provider"):
                if was_loaded:
                    sys.modules["litellm"].completion(model="gpt-4o", messages=[])
                else:
                    import litellm  # noqa: F401
        finally:
            restore()
        assert ("litellm" in sys.modules) == was_loaded, "a refused import leaves nothing behind"

    def test_a_scripted_exec_never_loads_the_provider(self, tmp_path):
        root = workspace(tmp_path, "noprovider")
        proc = exec_run(root, "--approve", "edit", script=FIX)
        assert proc.returncode == 0
        assert "scripted run: no provider module was loaded" in proc.stderr

    def test_a_commit_in_a_scripted_run_asks_no_provider_for_its_message(self, tmp_path):
        """W8: auto-commits are on unless ``--no-auto-commits``; in a Git
        workspace a scripted run that succeeds commits — and the way to a
        commit message is not a trip over the provider guard."""
        root = workspace(tmp_path, "commit")
        init_git(root)
        for key, value in (("user.name", "Test"), ("user.email", "t@t")):
            git(root, "config", key, value)
        proc = exec_run(root, "--approve", "edit", script=FIX)
        assert proc.returncode == 0
        assert "scripted run: no provider module was loaded" in proc.stderr
        assert "API call failed" not in proc.stderr, "the guard was tripped on the way to a commit message"
        assert "Failed to generate commit message" not in proc.stderr
        result = read_exec_output(proc.stdout).result()
        assert result.status == "succeeded" and result.commit, result.commit_skipped
        message = git(root, "log", "-1", "--format=%B")
        assert "(no commit message provided)" not in message and "scripted" in message
        assert "Co-authored-by: aiCoder" in message

    def test_routing_leaves_a_scripted_model_alone(self, tmp_path):
        from aicoder.routing import RoutingConfig, route_model_for_turn
        from aicoder.tests import run_harness as h

        coder = h.make_coder(tmp_path, [])
        coder.main_model = ScriptedModel(FIX)
        enabled = RoutingConfig(enabled=True, fast_model="deepseek/deepseek-chat", fast_modes=["act"])
        with patch("aicoder.routing.load_routing_config", return_value=enabled) as load:
            assert route_model_for_turn(coder, "act", "go") is coder.main_model
        load.assert_not_called()

    def test_load_script_checks_its_shape(self, tmp_path):
        write_script(tmp_path / "ok.json", FIX)
        assert load_script(tmp_path / "ok.json") == FIX
        for name, text in (("list", '{"text": "not a list"}'), ("call", '[{"text": "x", "calls": [{"tool": 1}]}]'),
                           ("turn", '["just text"]')):
            (tmp_path / f"{name}.json").write_text(text, encoding="utf-8")
            with pytest.raises(ValueError):
                load_script(tmp_path / f"{name}.json")
