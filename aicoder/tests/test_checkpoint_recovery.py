"""Tests for checkpoint recovery (W5 / H14): the identity of a tool call, the
operation journal, and the acceptance cases W5-1 … W5-5 of docs/stages/W5.md.

An interruption is a REAL process ending (``tests/w5_harness.py``): a child
process runs one scripted turn and ends itself hard at a named fault point;
the test then does what the next process does on the same workspace.  Every
assertion looks at the bytes on disk, at the event log or at git — never at
"a resume method was called".
"""
import json

import pytest

from aicoder.events.types import AgentEventRecord
from aicoder.recovery import journal as j
from aicoder.recovery.checkpoint_guard import (
    CheckpointGuard,
    get_guard,
    register_guard,
    unregister_guard,
)
from aicoder.tests import run_harness as h
from aicoder.tests import w5_harness as w

#: log.py as the fixture committed it (a text-mode write on this OS)
ORIGINAL = w.text_digest(w.LOG)


def appended() -> str:
    """Digest of log.py after the append, as a text-mode write lands it."""
    return w.text_digest(w.LOG.replace(w.SEARCH, w.APPEND))


def abc(crash) -> list[str]:
    return [crash.content(name) for name in ("a.py", "b.py", "c.py")]


def op_id_of(crash, tool: str, nth: int = 0) -> str:
    return w.of_tool(crash.before(), "tool_call", tool)[nth]["tool_call_id"]


# ---------------------------------------------------------------------------
# An operation is its id
# ---------------------------------------------------------------------------


def ev(seq, kind, payload, iteration=0, run_id="run-1"):
    return AgentEventRecord(event_id=f"e{seq}", session_id="s", iteration=iteration, kind=kind,
                            payload=payload, run_id=run_id, seq=seq)


COUNTER: list = [0]


def event(kind, payload, iteration=0, run_id="run-1"):
    COUNTER[0] += 1
    return ev(COUNTER[0], kind, payload, iteration, run_id)


def call(op_id, tool="search_files", params=None, step="s1", iteration=0, run_id="run-1"):
    return event("tool_call", {"step_id": step, "tool_name": tool, "tool_input": params or {}, "tool_call_id": op_id},
                 iteration, run_id)


def result(op_id, tool="search_files", output="ok", step="s1", iteration=0, run_id="run-1", error=False):
    payload = {"step_id": step, "tool_call_id": op_id, "tool_meta": {"success": not error, "tool_name": tool}}
    payload["error" if error else "observation"] = output
    return event("tool_error" if error else "tool_result", payload, iteration, run_id)


class TestAnOperationIsItsId:
    def test_the_id_is_the_identity(self):
        g = CheckpointGuard()
        g.mark_completed("edit_file", {"path": "a.py"}, tool_call_id="tc_1", observation={"output": "x"})
        assert g.is_completed("edit_file", {"path": "a.py"}, "tc_1")
        # the same operation, whatever one might guess about its arguments
        assert g.is_completed("edit_file", {"path": "other.py", "search": "different"}, "tc_1")
        assert not g.is_completed("edit_file", {"path": "a.py"}, "tc_2")

    def test_without_an_id_nothing_is_claimed(self):
        g = CheckpointGuard()
        g.mark_completed("read_file", {"path": "a.py"})
        assert g.completed_count == 0
        assert not g.is_completed("read_file", {"path": "a.py"})

    def test_the_same_request_twice_in_one_session_is_two_operations(self):
        events = [call("tc_1", params={"regex": "x"}), result("tc_1"),
                  call("tc_2", params={"regex": "x"}, step="s2", iteration=1, run_id="run-2"),
                  result("tc_2", step="s2", iteration=1, run_id="run-2")]
        g = CheckpointGuard.from_events(events)
        assert g.completed_count == 2
        assert not g.is_completed("search_files", {"regex": "x"}, "tc_3")  # a third one is new as well

    def test_only_the_events_of_the_run_in_question(self):
        events = [call("tc_1"), result("tc_1")]
        assert CheckpointGuard.from_events(events, run_id="run-1").completed_count == 1
        assert CheckpointGuard.from_events(events, run_id="run-2").completed_count == 0

    def test_registry(self):
        g = CheckpointGuard()
        register_guard("w5-reg", g)
        assert get_guard("w5-reg") is g
        unregister_guard("w5-reg")
        assert get_guard("w5-reg") is None


class TestFromEvents:
    def test_pairs_by_id_not_by_position(self):
        events = [call("tc_a", "write_file", {"path": "a.py"}), call("tc_b", "write_file", {"path": "b.py"}),
                  result("tc_b", "write_file", output="b"), result("tc_a", "write_file", output="a")]
        g = CheckpointGuard.from_events(events)
        assert g.get_observation("write_file", {}, "tc_a")["output"] == "a"
        assert g.get_observation("write_file", {}, "tc_b")["output"] == "b"

    def test_events_written_before_ids_existed_are_not_identified(self):
        """A call that carries no id cannot be told apart from a later,
        legitimate request with the same arguments — so none of them is
        claimed as done."""
        events = [ev(1, "tool_call", {"step_id": "s1", "tool_name": "search_files", "tool_input": {"regex": "x"}}),
                  ev(2, "tool_result", {"step_id": "s1", "observation": "ok", "tool_meta": {"success": True}})]
        assert CheckpointGuard.from_events(events).completed_count == 0

    def test_tool_error_completes_a_call(self):
        g = CheckpointGuard.from_events([call("tc_1"), result("tc_1", error=True, output="denied")])
        assert g.is_completed("search_files", {}, "tc_1")
        assert g.get_observation("search_files", {}, "tc_1")["success"] is False

    def test_a_call_without_a_result_is_not_completed(self):
        assert CheckpointGuard.from_events([call("tc_1")]).completed_count == 0

    def test_a_call_the_budget_refused_is_not_a_completed_one(self):
        events = [call("tc_1"), event("tool_skipped", {"tool_call_id": "tc_1", "tool_name": "search_files",
                                                       "reason": "Not executed", "code": "budget_exhausted"})]
        assert CheckpointGuard.from_events(events).completed_count == 0

    def test_the_effect_of_a_completed_write_is_kept(self):
        effect = {"action": "created", "path": "a.py", "before": "", "after": "d", "tool": "write_file"}
        events = [call("tc_1", "write_file", {"path": "a.py"}),
                  event("tool_result", {"tool_call_id": "tc_1", "observation": "ok",
                                        "tool_meta": {"success": True, "tool_name": "write_file", "effects": [effect]}})]
        assert CheckpointGuard.from_events(events).get_observation("write_file", {}, "tc_1")["effects"] == [effect]


class TestTwoIdenticalCallsInOneRound:
    def test_both_run(self, tmp_path):
        root = w.workspace(tmp_path, "twice", {"a.py": "x = 1\n"})
        script = ["Both.\n" + h.read("a.py") + h.read("a.py"), "Done."]
        result = h.run(h.make_coder(root, script), "read a.py twice")
        assert result.usage.tool_calls == 2
        ids = [e["payload"]["tool_call_id"] for e in h.events(root) if e["kind"] == "tool_call"]
        assert len(ids) == 2 and ids[0] != ids[1]       # two calls, two ids
        assert len([e for e in h.events(root) if e["kind"] == "tool_result"]) == 2


class TestExecuteToolNodeWithGuard:
    def test_skips_completed_tool(self, tmp_path):
        from aicoder.graph.nodes import execute_tool_node
        from aicoder.graph.state import register_coder, unregister_coder

        session_id = "test-guard-integ"
        coder = w.fresh(tmp_path, session_id, ["done"])[0]
        (tmp_path / "existing.py").write_text("content\n", encoding="utf-8")
        register_coder(session_id, coder)

        guard = CheckpointGuard()
        guard.mark_completed("read_file", {"path": "existing.py"}, tool_call_id="tc_done",
                             observation={"tool_name": "read_file", "success": True,
                                          "output": "previously read content", "error": "", "rejected": False})
        register_guard(session_id, guard)
        try:
            state = {"session_id": session_id, "mode": "act", "root": str(tmp_path), "loop_count": 1,
                     "pending_tool_calls": [{"name": "read_file", "params": {"path": "existing.py"},
                                             "tool_call_id": "tc_done"}],
                     "tool_observations": []}
            observations = execute_tool_node(state).get("tool_observations", [])
            assert len(observations) == 1
            assert observations[0]["output"] == "previously read content"
            assert observations[0]["tool_call_id"] == "tc_done"
        finally:
            unregister_guard(session_id)
            unregister_coder(session_id)

    def test_executes_new_tool(self, tmp_path):
        from aicoder.graph.nodes import execute_tool_node
        from aicoder.graph.state import register_coder, unregister_coder

        (tmp_path / "test.py").write_text("x = 1\n", encoding="utf-8")
        session_id = "test-no-guard"
        coder = w.fresh(tmp_path, session_id, ["done"])[0]
        register_coder(session_id, coder)
        try:
            state = {"session_id": session_id, "mode": "act", "root": str(tmp_path), "loop_count": 0,
                     "pending_tool_calls": [{"name": "read_file", "params": {"path": "test.py"},
                                             "tool_call_id": "tc_new"}],
                     "tool_observations": []}
            observations = execute_tool_node(state)["tool_observations"]
            assert len(observations) == 1 and observations[0]["success"] is True
        finally:
            unregister_coder(session_id)


# ---------------------------------------------------------------------------
# the journal
# ---------------------------------------------------------------------------


AFTER = "a" * 64


def journal_events() -> list[AgentEventRecord]:
    """The log of a run that wrote one file, by the book — the checkpoint is
    what the journal would really write: the progress folded so far."""
    COUNTER[0] = 0  # seq 1 … 6: this test reads them
    events = [
        event("run_started", {"run_id": "run-1", "session_id": "s", "task_id": "task-1", "goal": "write a.py",                              "budget": {"max_model_calls": 5}, "baseline": {"git": True, "head": "h"},
                              "user_dirty_paths": ["u.txt"]}),
        event("budget_updated", {"dimension": "model_calls", "used": {"model_calls": 1, "tool_calls": 0,
                                                                        "repairs": 0, "seconds": 1.5}}),
        event("tool_call", {"step_id": "s1", "tool_name": "write_file", "tool_input": {"path": "a.py", "content": "x"},
                            "tool_call_id": "tc_1"}),
        event("op_started", {"op_id": "tc_1", "tool": "write_file", "verifiable": True,
                             "targets": [{"path": "a.py", "before": "", "content": "c"}]}),
        event("tool_result", {"tool_call_id": "tc_1", "observation": "ok",
                              "tool_meta": {"success": True, "tool_name": "write_file",
                                            "effects": [{"action": "created", "path": "a.py", "before": "", "after": AFTER}]}}),
    ]
    folded = j.Progress()
    for e in events:
        j.fold_event(folded, e)
    return events + [event("run_checkpoint", folded.to_checkpoint())]


class TestFold:
    def test_tracks_operations_versions_and_budget(self):
        p = j.recover(journal_events(), "run-1")
        assert p.ops["tc_1"].state == "done"
        assert p.versions == {"a.py": AFTER}
        assert p.budget_used["model_calls"] == 1 and p.budget_used["seconds"] == 1.5
        assert (p.task_id, p.goal, p.user_dirty_paths, p.budget_limits) == ("task-1", "write a.py", ["u.txt"], {"max_model_calls": 5})
        assert p.last_event_seq == 6 and p.interrupted

    def test_a_finished_run_is_not_interrupted(self):
        events = journal_events() + [event("run_finished", {"status": "succeeded"})]
        assert j.recover(events, "run-1").interrupted is False

    def test_content_digest_ignores_the_newline_convention(self):
        assert j.content_digest("a\nb\n") == j.content_digest("a\r\nb\r\n")

    def test_verify_content_reads_what_is_there(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        assert j.verify_content(str(tmp_path), "a.py", j.content_digest("x = 1\n"))
        assert not j.verify_content(str(tmp_path), "a.py", j.content_digest("x = 2\n"))
        assert not j.verify_content(str(tmp_path), "missing.py", j.content_digest(""))


class TestClassify:
    def record(self, tmp_path, *, started=None, result_=None, skipped=None):
        (tmp_path / "t.py").write_text("new\n", encoding="utf-8")
        op = j.OpRecord(op_id="tc_1", tool="write_file", params={"path": "t.py", "content": "new\n"},
                        started=started, result=result_, skipped=skipped)
        return j.classify(op, str(tmp_path))

    def test_done_awaiting_refused(self, tmp_path):
        assert self.record(tmp_path, result_={"tool_meta": {}}) == "done"
        assert self.record(tmp_path, skipped={"code": "budget_exhausted"}) == "refused"
        assert self.record(tmp_path) == "awaiting"

    def test_started_and_unchanged_is_not_started(self, tmp_path):
        # record() writes t.py as "new\n" — what a text-mode write lands is the "before"
        started = {"verifiable": True, "targets": [{"path": "t.py", "before": w.text_digest("new\n"),
                                                     "content": j.content_digest("something else\n")}]}
        assert self.record(tmp_path, started=started) == "not_started"

    def test_started_and_landed_is_recorded(self, tmp_path):
        started = {"verifiable": True, "targets": [{"path": "t.py", "before": ORIGINAL,
                                                     "content": j.content_digest("new\n")}]}
        assert self.record(tmp_path, started=started) == "recorded"

    def test_started_and_something_else_is_unknown(self, tmp_path):
        started = {"verifiable": True, "targets": [{"path": "t.py", "before": ORIGINAL,
                                                     "content": j.content_digest("neither\n")}]}
        assert self.record(tmp_path, started=started) == "unknown"

    def test_a_shell_command_is_never_verified(self, tmp_path):
        assert self.record(tmp_path, started={"verifiable": False, "targets": []}) == "unknown"
        # even when the file it named is untouched
        assert self.record(tmp_path, started={"verifiable": False, "targets": [
            {"path": "t.py", "before": w.digest(tmp_path / "t.py"), "content": ""}]}) == "unknown"


class TestTheJournalInARun:
    def test_every_write_is_journaled_before_it_lands(self, tmp_path):
        root = w.workspace(tmp_path, "j2", {"log.py": w.LOG})
        h.run(h.make_coder(root, [w.SCENARIOS["append"]["script"][0], "Done."], approval=w.EDITS_OK), "append")
        timeline = w.timeline(h.events(root))
        kinds = [e["kind"] for e in timeline]
        op_id = next(e["op"] for e in timeline if e["kind"] == "tool_call")
        started = next(e for e in timeline if e["kind"] == "op_started")
        assert started["op"] == op_id
        assert started["targets"] == [{"path": "log.py", "before": w.short(ORIGINAL),
                                       "content": j.content_digest(w.LOG.replace(w.SEARCH, w.APPEND))[:12]}]
        assert kinds.index("op_started") < kinds.index("tool_result")
        done = next(e for e in timeline if e["kind"] == "tool_result")
        assert done["op"] == op_id and done["effects"][0]["after"] == appended()[:12]
        assert started["verifiable"] is True

    def test_a_checkpoint_follows_every_operation(self, tmp_path):
        root = w.workspace(tmp_path, "j3", w.SCENARIOS["round"]["files"])
        h.run(h.make_coder(root, w.SCENARIOS["round"]["script"], approval=w.EDITS_OK), "round")
        events = h.events(root)
        checkpoints = [e for e in events if e["kind"] == "run_checkpoint"]
        results = [e for e in events if e["kind"] == "tool_result"]
        # one right after each write: it covers exactly that result
        assert [c["payload"]["last_event_seq"] for c in checkpoints][:len(results)] == [r["seq"] for r in results]
        # and one after verification, before the run ended
        finished = [e for e in events if e["kind"] == "run_finished"][0]
        assert results[-1]["seq"] <= checkpoints[-1]["payload"]["last_event_seq"] < finished["seq"]
        assert checkpoints[-1]["payload"]["versions"] == {"a.py": w.text_digest("A = 2\n"),
                                                           "b.py": w.text_digest("B = 2\n"),
                                                           "c.py": w.text_digest("C = 2\n")}

    def test_a_checkpoint_carries_progress_only(self, tmp_path):
        """A checkpoint is digests and counters — never a copy of what was
        written, and never a file the task did not touch."""
        root = w.workspace(tmp_path, "j6", {"log.py": w.LOG, "unrelated.txt": "u = 1\n"})
        secret = "api_key = 'sk-not-to-be-kept'\n"
        h.run(h.make_coder(root, ["Writing.\n" + w.write("notes.txt", secret), "Done."], approval=w.EDITS_OK), "write")
        checkpoints = [e["payload"] for e in h.events(root) if e["kind"] == "run_checkpoint"]
        text = json.dumps(checkpoints)
        assert "sk-not-to-be-kept" not in text and "api_key" not in text
        assert set(checkpoints[0]) == {"run_id", "last_event_seq", "iteration", "phase", "versions",
                                       "unresolved", "unseen", "budget_used", "stall", "ops", "checkpoints"}
        assert set(next(iter(checkpoints[0]["ops"].values()))) == {
            "tool", "state", "iteration", "step_id", "seq_call", "seq_started", "seq_result", "seq_skipped"}
        assert "unrelated.txt" not in text and list(checkpoints[-1]["versions"]) == ["notes.txt"]

    def test_cot_call_ids_are_unique_per_call(self, tmp_path):
        root = w.workspace(tmp_path, "j4", {"a.py": "x = 1\n", "b.py": "y = 2\n"})
        script = ["A.\n" + h.read("a.py"), "B.\n" + h.read("b.py"), "Done."]
        h.run(h.make_coder(root, script), "read both")
        ids = [e["payload"]["tool_call_id"] for e in h.events(root) if e["kind"] == "tool_call"]
        assert len(ids) == len(set(ids)) == 2

    def test_progress_from_the_checkpoint_equals_the_whole_log(self, tmp_path):
        root = w.workspace(tmp_path, "j5", {"calc.py": "def add(a, b):\n    return a + b\n"})
        script = ["One.\n" + w.write("a.py", "x = 1\n"), "Two.\n" + w.write("b.py", "y = 2\n"), "Done."]
        h.run(h.make_coder(root, script, approval=w.EDITS_OK), "write two")
        events = h.events(root)
        full = j.recover(events)
        last = [e for e in events if e["kind"] == "run_checkpoint"][-1]
        from_checkpoint = j.recover([e for e in events if e["seq"] <= last["seq"]])
        assert from_checkpoint.versions == full.versions
        assert {k: v.state for k, v in from_checkpoint.ops.items()} == {k: v.state for k, v in full.ops.items()}
        assert from_checkpoint.budget_used["tool_calls"] == full.budget_used["tool_calls"] == 2


# ---------------------------------------------------------------------------
# W5-1  ended before the write
# ---------------------------------------------------------------------------


class TestW5_1_EndedBeforeTheWrite:
    def test_nothing_happened_then_it_ran_once(self, tmp_path):
        c = w.crash(tmp_path, "w5-1", "append", "before_write")
        assert c.exit_code == w.HARD_EXIT, c.stderr
        before = c.before()
        assert c.digest("log.py") == ORIGINAL                # no side effect
        assert "op_started" in w.kinds(before) and "tool_result" not in w.kinds(before)
        assert not h.finished(c.root, c.session)              # no terminal event
        op = op_id_of(c, "edit_file")

        result, io = w.resume(c.root, c.session)
        lines = w.lines_of(io)
        assert c.g_count() == 1 and c.digest("log.py") == appended()
        assert any("runs once now" in line and "edit_file log.py" in line for line in lines)
        assert io.approvals == []                             # the recorded authorization still covered it
        assert result.status == "succeeded"
        after = w.after_resume(c)
        writes = w.of_tool(after, "tool_result", "edit_file")
        assert len(writes) == 1 and writes[0]["tool_call_id"] == op   # the same operation id, one result
        assert writes[0]["tool_meta"]["effects"][0]["before"] == ORIGINAL
        assert len(w.of_tool(after, "op_started", "edit_file")) == 1  # started once in this attempt

    def test_second_of_three(self, tmp_path):
        c = w.crash(tmp_path, "w5-1-round", "round", "before_write", nth=2)
        assert abc(c) == ["A = 2\n", "B = 1\n", "C = 1\n"]   # a done, b not written, c never reached
        result, io = w.resume(c.root, c.session)
        assert abc(c) == ["A = 2\n", "B = 2\n", "C = 2\n"]
        assert result.status == "succeeded"
        after = w.after_resume(c)
        # in the order they were intended: b.py first, then c.py
        assert [p["op_id"] for p in w.of_tool(after, "op_started")] == ["tc_0_1", "tc_0_2"]
        assert "a.py" not in {t["path"] for p in w.of_tool(after, "op_started") for t in p["targets"]}

    def test_the_same_under_function_calling(self, tmp_path):
        c = w.crash(tmp_path, "w5-1-fc", "append-fc", "before_write")
        assert c.exit_code == w.HARD_EXIT, c.stderr
        assert c.digest("log.py") == ORIGINAL
        result, io = w.resume(c.root, c.session)
        assert c.g_count() == 1 and c.digest("log.py") == appended()
        assert io.approvals == [] and result.status == "succeeded"


# ---------------------------------------------------------------------------
# W5-2  ended after the write, before the result
# ---------------------------------------------------------------------------


class TestW5_2_EndedAfterTheWrite:
    def test_the_write_had_landed_it_is_recorded_and_not_repeated(self, tmp_path):
        c = w.crash(tmp_path, "w5-2", "append", "after_write")
        assert c.exit_code == w.HARD_EXIT, c.stderr
        assert c.digest("log.py") == appended()              # on disk …
        assert "tool_result" not in w.kinds(c.before())      # … but never reported

        result, io = w.resume(c.root, c.session)
        lines = w.lines_of(io)
        assert c.g_count() == 1 and c.digest("log.py") == appended()
        assert any("verified by digest" in line and "not repeated" in line for line in lines)
        assert io.approvals == []
        assert result.status == "succeeded"
        assert result.changed_files == {"log.py": appended()}
        after = w.after_resume(c)
        assert w.of_tool(after, "op_started", "edit_file") == []        # never started again
        recorded = w.of_tool(after, "tool_result", "edit_file")
        assert len(recorded) == 1 and recorded[0].get("recovered") is True
        assert recorded[0]["tool_call_id"] == op_id_of(c, "edit_file")

    def test_second_of_three(self, tmp_path):
        c = w.crash(tmp_path, "w5-2-round", "round", "after_write", nth=2)
        assert abc(c) == ["A = 2\n", "B = 2\n", "C = 1\n"]
        result, io = w.resume(c.root, c.session)
        assert abc(c) == ["A = 2\n", "B = 2\n", "C = 2\n"]
        after = w.after_resume(c)
        assert len([r for r in w.of_tool(after, "tool_result") if r.get("recovered")]) == 1   # b.py
        assert len(w.of_tool(after, "op_started")) == 1                                   # c.py only
        assert result.status == "succeeded"

    def test_when_it_cannot_be_verified_it_pauses(self, tmp_path):
        c = w.crash(tmp_path, "w5-2-other", "append", "after_write")
        (c.root / "log.py").write_text("x = 1\n", encoding="utf-8", newline="")  # neither the old nor the intended
        result, io = w.resume(c.root, c.session)
        assert c.content("log.py") == "x = 1\n"              # nothing overwritten, nothing appended
        assert w.of_tool(w.after_resume(c), "op_started") == []   # and not repeated
        assert any("changed since the run last saw it" in line and "log.py" in line for line in w.lines_of(io))

    def test_the_same_under_function_calling(self, tmp_path):
        c = w.crash(tmp_path, "w5-2-fc", "append-fc", "after_write")
        assert c.digest("log.py") == appended()
        result, io = w.resume(c.root, c.session)
        assert c.g_count() == 1 and w.of_tool(w.after_resume(c), "op_started", "edit_file") == []


# ---------------------------------------------------------------------------
# W5-3  result stored, checkpoint not updated
# ---------------------------------------------------------------------------


class TestW5_3_ResultStoredCheckpointStale:
    def test_progress_is_completed_from_the_events(self, tmp_path):
        c = w.crash(tmp_path, "w5-3", "round", "before_checkpoint", nth=2)
        assert c.exit_code == w.HARD_EXIT, c.stderr
        before = c.before()
        results = [e for e in before if e["kind"] == "tool_result"]
        checkpoints = [e for e in before if e["kind"] == "run_checkpoint"]
        assert len(results) == 2 and len(checkpoints) == 1   # a.py is covered; b.py's result is not
        assert checkpoints[0]["payload"]["last_event_seq"] < results[1]["seq"]
        assert abc(c) == ["A = 2\n", "B = 2\n", "C = 1\n"]

        result, io = w.resume(c.root, c.session)
        lines = w.lines_of(io)
        assert any("event(s) after it were applied" in line for line in lines)
        assert any("completed steps (2)" in line for line in lines)
        assert abc(c) == ["A = 2\n", "B = 2\n", "C = 2\n"]   # each exactly once
        after = w.after_resume(c)
        assert len(w.of_tool(after, "op_started")) == 1      # only c.py ran
        # the budget is not given back: two tool calls before, one now; one model call before, one now
        assert result.budget["used"]["tool_calls"] == 3
        assert result.budget["used"]["model_calls"] == 2
        assert result.changed_files == {"a.py": w.text_digest("A = 2\n"), "b.py": w.text_digest("B = 2\n"),
                                        "c.py": w.text_digest("C = 2\n")}

    def test_a_single_write_with_no_checkpoint_yet(self, tmp_path):
        c = w.crash(tmp_path, "w5-3-one", "append", "before_checkpoint")
        assert "tool_result" in w.kinds(c.before()) and "run_checkpoint" not in w.kinds(c.before())
        result, io = w.resume(c.root, c.session)
        assert any("whole log was replayed" in line for line in w.lines_of(io))
        assert c.g_count() == 1
        assert result.budget["used"]["tool_calls"] == 1      # the write before the crash is the one on disk
        assert w.of_tool(w.after_resume(c), "op_started") == []

    def test_a_normal_run_leaves_nothing_to_catch_up(self, tmp_path):
        root = w.workspace(tmp_path, "w5-3-ok", {"log.py": w.LOG})
        h.run(h.make_coder(root, w.SCENARIOS["append"]["script"], approval=w.EDITS_OK), "append")
        events = h.events(root)
        last_result = [e for e in events if e["kind"] == "tool_result"][-1]
        assert all(cp["payload"]["last_event_seq"] >= last_result["seq"] for cp in c_checkpoints(events))
        assert len(h.finished(root)) == 1


def c_checkpoints(events):
    return [e for e in events if e["kind"] == "run_checkpoint"]


# ---------------------------------------------------------------------------
# W5-4  the user edited the same file; three kinds of git change are waiting
# ---------------------------------------------------------------------------

THEIR_STATUS = [" M log.py", "M  staged.txt", " M unstaged.txt", "?? untracked.txt"]  # staged.txt is tracked, then edited and added


class TestW5_4_TheUserEditedTheSameFile:
    @pytest.mark.parametrize("point", ["before_write", "after_write", "before_checkpoint"])
    def test_conflict_reported_user_content_and_staging_kept(self, tmp_path, point):
        c = w.crash(tmp_path, f"w5-4-{point}", "append", point, three_kinds=True)
        (c.root / "log.py").write_text(w.USER_EDIT, encoding="utf-8", newline="")
        before = c.look()
        assert before["git_status"] == THEIR_STATUS

        result, io = w.resume(c.root, c.session)
        after = c.look()
        lines = w.lines_of(io)
        assert c.content("log.py") == w.USER_EDIT            # the user's edit is the file
        assert c.g_count() == 0
        assert after["files"] == before["files"]             # it and every other file
        assert after["index"] == before["index"]             # the staging area is as the user left it
        assert after["git_status"] == before["git_status"]
        assert after["git_diff_cached_stat"] == before["git_diff_cached_stat"]
        conflict = [line for line in lines if "changed since the run last saw it" in line]
        assert conflict and "log.py" in conflict[0]
        assert any("kept and not touched (3)" in line and "staged.txt (staged)" in line
                   and "unstaged.txt (unstaged)" in line and "untracked.txt (untracked)" in line for line in lines)
        assert w.of_tool(w.after_resume(c), "op_started") == []   # nothing was retried over the user's edit
        assert (c.root / "staged.txt").read_text(encoding="utf-8") == "s1\n"
        assert (c.root / "unstaged.txt").read_text(encoding="utf-8") == "u1\n"
        assert (c.root / "untracked.txt").read_text(encoding="utf-8") == "n0\n"

    def test_without_a_user_edit_the_three_kinds_are_listed_and_left_alone(self, tmp_path):
        c = w.crash(tmp_path, "w5-4-clean", "append", "before_checkpoint", three_kinds=True)
        before = c.look()
        result, io = w.resume(c.root, c.session)
        lines = w.lines_of(io)
        assert c.g_count() == 1
        assert any("conflicts (0)" in line for line in lines)
        assert not any("changed outside the run" in line for line in lines)
        assert c.look()["index"] == before["index"]
        assert sorted(c.look()["git_status"]) == sorted([" M log.py"] + THEIR_STATUS[1:])


# ---------------------------------------------------------------------------
# W5-5  approval pending; a shell command whose result is unknown
# ---------------------------------------------------------------------------


class TestW5_5_ApprovalAndUnknownShell:
    ASK = w.SAME_SETTINGS["ask"]      # the tier the crashed process was in: edits need a confirmation

    def test_a_plain_message_does_not_approve(self, tmp_path):
        c = w.crash(tmp_path, "w5-5-plain", "approval", "waiting_approval")
        assert c.exit_code == w.HARD_EXIT, c.stderr
        assert c.digest("notes.txt") is None
        assert "op_started" not in w.kinds(c.before())       # it never got as far as being authorized

        result, io = w.plain_message(c.root, c.session, approval=self.ASK)
        assert c.digest("notes.txt") is None                 # not approved, not run
        assert result.run_id != c.run_id                     # a plain message is a new task
        assert w.about(io, "/resume-task")                   # … which says how to continue the interrupted one

    def test_resume_asks_again_and_the_answer_decides(self, tmp_path):
        refused = w.crash(tmp_path, "w5-5-no", "approval", "waiting_approval")
        result, io = w.resume(refused.root, refused.session, answers=[False], approval=self.ASK)
        assert refused.digest("notes.txt") is None
        assert len(io.approvals) == 1 and "write_file" in io.approvals[0]
        assert (result.status, result.finish_reason) == ("blocked", "key_operation_rejected")

        allowed = w.crash(tmp_path, "w5-5-yes", "approval", "waiting_approval")
        result, io = w.resume(allowed.root, allowed.session, answers=[True], approval=self.ASK)
        assert allowed.content("notes.txt") == w.NOTES
        assert len(io.approvals) == 1                        # asked once, answered once
        assert result.status == "succeeded"

    def test_the_tier_of_the_continuing_process_decides(self, tmp_path):
        """The permission step is the current one: restarted in a tier that
        auto-approves edits, the pending write needs no prompt — that is the
        user's setting now, not an approval smuggled in by a plain message."""
        c = w.crash(tmp_path, "w5-5-tier", "approval", "waiting_approval")
        result, io = w.resume(c.root, c.session, approval=w.EDITS_OK)
        assert c.content("notes.txt") == w.NOTES and io.approvals == []
        assert result.status == "succeeded"

    def test_an_unknown_shell_outcome_is_not_re_run_unless_confirmed(self, tmp_path):
        c = w.crash(tmp_path, "w5-5-shell", "shell", "after_shell")
        assert c.digest("made.txt") is not None              # the command ran …
        assert "op_started" in w.kinds(c.before()) and "tool_result" not in w.kinds(c.before())  # … its result is unknown
        original = op_id_of(c, "run_shell")

        result, io = w.resume(c.root, c.session, answers=[False], approval=w.SAME_SETTINGS["all"])
        after = w.after_resume(c)
        assert w.of_tool(after, "op_started", "run_shell") == []      # not re-run
        assert any("outcome unknown" in line and "NOT re-run" in line for line in w.lines_of(io))
        assert len(io.confirms) == 1                           # one explicit question, answered no
        assert result.unresolved_changes == 1                  # the command may have changed something

        again = w.crash(tmp_path, "w5-5-shell-yes", "shell", "after_shell")
        result, io = w.resume(again.root, again.session, answers=[True], approval=w.SAME_SETTINGS["all"])
        after = w.after_resume(again)
        started = w.of_tool(after, "op_started", "run_shell")
        assert len(started) == 1 and started[0]["op_id"] != original   # a new operation id …
        assert len(w.of_tool(after, "tool_result", "run_shell")) == 1  # … so the same command runs

    def test_two_identical_requests_in_one_session_both_run(self, tmp_path):
        root = w.workspace(tmp_path, "same", {"a.py": "x = 1\n"})
        session = w.new_session()
        for _ in range(2):
            result = h.run(h.make_coder(root, ["Reading.\n" + h.read("a.py"), "Done."], session=session), "read a.py")
            assert result.usage.tool_calls == 1
        assert len([e for e in h.events(root, session) if e["kind"] == "tool_result"]) == 2

    def test_with_the_checkpoint_enabled_a_plain_message_approves_nothing(self, tmp_path):
        c = w.crash(tmp_path, "w5-5-cp", "approval", "waiting_approval", checkpointer=True)
        from aicoder.graph.checkpointer import get_checkpointer

        checkpointer = get_checkpointer(str(tmp_path / "w5-5-cp-checkpoints.sqlite"))
        result, io = w.plain_message(c.root, c.session, checkpointer=checkpointer, approval=self.ASK)
        assert c.digest("notes.txt") is None
        assert w.about(io, "/resume-task")

        io = w.CountingIO([False])
        result, io = w.resume(c.root, c.session, io=io, approval=self.ASK)
        assert c.digest("notes.txt") is None and len(io.approvals) == 1   # asked again, not assumed


# ---------------------------------------------------------------------------
# bookkeeping of the interrupted attempt
# ---------------------------------------------------------------------------


class TestBookkeeping:
    def test_the_interrupted_run_gets_exactly_one_terminal_record(self, tmp_path):
        c = w.crash(tmp_path, "book", "append", "after_write")
        assert len(h.finished(c.root, c.session)) == 0
        w.resume(c.root, c.session)
        events = h.events(c.root, c.session)
        closed = [e["payload"] for e in h.finished(c.root, c.session) if e["payload"]["run_id"] == c.run_id]
        assert len(closed) == 1
        assert (closed[0]["status"], closed[0]["finish_reason"]) == ("failed", "interrupted")
        assert closed[0]["changed_files"] == {"log.py": appended()}
        per_run = [e["payload"]["run_id"] for e in h.finished(c.root, c.session)]
        assert len(per_run) == len(set(per_run)) == 2        # every attempt ends exactly once
        starts = [e["payload"] for e in events if e["kind"] == "run_started"]
        assert starts[1]["resumed_from"] == c.run_id and starts[1]["task_id"] == starts[0]["task_id"]

    def test_resuming_again_finds_nothing_to_do(self, tmp_path):
        c = w.crash(tmp_path, "book2", "append", "after_write")
        w.resume(c.root, c.session)
        result, io = w.resume(c.root, c.session)
        assert result is None and c.g_count() == 1
        assert any("no interrupted task" in line.lower() for line in w.lines_of(io))
