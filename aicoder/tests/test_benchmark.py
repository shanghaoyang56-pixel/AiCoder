"""Tests for the coding benchmark — judges, metrics, the runner's isolation, the CLI.

Nothing here needs an API key: the judges are checked against known
workspace states, the runs are scripted (``aicoder/scripted.py``), and every
check looks at what a process wrote or left on disk.  W6-2 and W6-3 of
docs/stages/W6.md are ``TestJudges`` and ``TestRunnerIsolation``.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aicoder.benchmark.metrics import compare, render_summary, summarize
from aicoder.benchmark.runner import (
    APPROVE,
    BenchmarkReport,
    TaskResult,
    _log_facts,
    collect_task_metrics,
    exec_argv,
    render_report,
    run_benchmark,
    run_benchmark_cli,
    run_task,
)
from aicoder.benchmark.selftest import selftest
from aicoder.benchmark import tasks_real
from aicoder.benchmark.tasks import ALL_TASKS, CATEGORIES, BenchmarkTask, get_task, run_py, write_files

REPO = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# the registry
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_shape(self):
        ids = [t.id for t in ALL_TASKS]
        assert len(ids) == len(set(ids)), "task ids must be unique"
        assert len(ids) == 40, f"20 original + 12 of W6 + 8 hard ones, got {len(ids)}"
        assert all(t.setup is not None and t.validate is not None for t in ALL_TASKS)
        assert all(t.category in CATEGORIES for t in ALL_TASKS)

    def test_twelve_new_tasks_three_kinds_each(self):
        counts = {category: sum(1 for t in ALL_TASKS if t.category == category) for category in CATEGORIES}
        assert counts == {"single-file": 20, "multi-file": 3, "subproject": 3, "repair": 3, "recovery": 3, "hard": 8}

    def test_every_task_carries_its_own_answers(self):
        for task in ALL_TASKS:
            assert bool(task.solved) != task.impossible, f"{task.id}: no reference solution"
            if task.category == "recovery":  # the first attempt ends mid-turn; the next one closes
                assert len(task.reference_script) == 1 and task.reference_script[0]["calls"], task.id
                assert task.resume_script[-1]["calls"] == [], task.id
            else:
                assert len(task.reference_script) >= 1 and task.reference_script[-1]["calls"] == [], task.id
            claim = task.claim_script
            assert claim[-1]["calls"] == [] and claim[-1]["text"].strip(), f"{task.id}: it ends by saying it is done"
            if task.impossible:  # its false completion edits the tests
                assert any(turn["calls"] for turn in claim) and "test_subset" in task.required_checks, task.id
            elif task.category != "repair":  # a repair's false completion does the wrong first version first
                assert not any(turn["calls"] for turn in claim), f"{task.id}: the false completion must not change anything"
            if task.category == "recovery":
                assert task.interrupt.startswith("w5_") and task.git, task.id
            if task.category in ("repair", "subproject"):
                assert "test_subset" in task.required_checks, task.id
            if task.category == "subproject":
                assert task.check_run is not None, task.id


# ---------------------------------------------------------------------------
# the judges (W6-2)
# ---------------------------------------------------------------------------


def _id(task):
    return task.id


class TestJudges:
    @pytest.mark.parametrize("task", ALL_TASKS, ids=_id)
    def test_rejects_the_initial_state_and_bad_samples_accepts_the_reference(self, task, tmp_path):
        report = selftest([task])
        assert report.ok, report.problems
        row = report.rows[0]
        assert row.initial_rejected and row.reference_accepted
        assert row.bad_rejected and all(row.bad_rejected), task.id

    @pytest.mark.parametrize("body, code, said", [
        ("return [n, 0]", "assert f(1) == [1]", "AssertionError: f(1) == [1] -- got [1, 0]"),
        ("return n", "assert f(0)", "AssertionError: f(0)"),
        ("return n", "assert f(1) == 2, 'the sum'", "AssertionError: the sum"),
    ])
    def test_a_failed_judge_says_what_failed(self, tmp_path, body, code, said):
        (tmp_path / "m.py").write_text(f"def f(n):\n    {body}\n", encoding="utf-8")
        assert run_py(tmp_path, f"from m import f\n{code}\n") == (False, said)

    def test_an_assert_in_the_workspace_keeps_its_traceback(self, tmp_path):
        (tmp_path / "m.py").write_text("def f():\n    assert False\n", encoding="utf-8")
        ok, detail = run_py(tmp_path, "from m import f\nassert f() == 1\n")
        assert not ok and "m.py" in detail

    def test_selftest_names_a_broken_judge(self):
        def always(root):
            return True, "ok"

        def raises(root):
            raise RuntimeError("judge exploded")

        def any_file(root):  # wrong: it would take any file for the answer
            return bool(list(root.glob("*.py"))), "no .py file"

        tasks = [
            BenchmarkTask(id="accepts_anything", description="d", prompt="p", setup=lambda r: None, validate=always,
                          solved={"x": "1"}),
            BenchmarkTask(id="judge_raises", description="d", prompt="p", setup=lambda r: None, validate=raises,
                          solved={"x": "1"}),
            BenchmarkTask(id="bad_sample_accepted", description="d", prompt="p", setup=lambda r: None, validate=any_file,
                          solved={"b.py": "1"}, bad_samples=[{"a.py": "1"}]),
        ]
        report = selftest(tasks)
        assert not report.ok
        assert any("ACCEPTS the initial state" in p for p in report.problems)
        assert any("judge raised" in p for p in report.problems)
        assert any("bad_sample_accepted: the judge ACCEPTS bad sample 1" in p for p in report.problems)
        text = report.to_dict()
        assert (text["tasks"], text["unique_ids"], text["bad_samples"], text["bad_rejected"]) == (3, 3, 1, 0)

    def test_selftest_needs_no_key_and_no_model(self, monkeypatch):
        from aicoder.scripted import forbid_provider_calls

        restore = forbid_provider_calls()  # importing or calling litellm raises while this is on
        try:
            for key in list(os.environ):
                if key.endswith("_API_KEY"):
                    monkeypatch.delenv(key)
            report = selftest([get_task("fix_slice_bound"), get_task("recover_before_write")])
        finally:
            restore()
        assert report.ok, report.problems


# ---------------------------------------------------------------------------
# the bugs this project really had
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not tasks_real.history_available(), reason="needs the full git history (CI has a shallow clone)")
class TestRealBugs:
    @pytest.mark.parametrize("task_id", list(tasks_real._COMMITS))
    def test_the_judge_tells_the_fix_from_the_bug(self, task_id):
        report = selftest([get_task(task_id)])
        assert report.ok, report.problems

    def test_a_run_uses_this_agent_on_the_old_tree(self, tmp_path):
        """Started inside the workspace, ``-m aicoder`` would be the old one."""
        result = run_task(get_task("real_cost_is_zero"), scripted=True, workdir=tmp_path / "ws")
        assert result.success and result.reported_success and not result.run_notes, (result.detail, result.run_notes)
        status = subprocess.run(["git", "status", "--short"], cwd=tmp_path / "ws", capture_output=True, text=True).stdout
        assert status.split() == ["M", "aicoder/observability/cost.py"]


class TestRealBugsWithoutHistory:
    def test_it_says_what_is_missing(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(tasks_real, "REPO", tmp_path)
        tasks_real.tasks.cache_clear()
        try:
            assert run_benchmark_cli(category="real-bug", self_test=True) == 2
            assert run_benchmark_cli(task_id="real_call_order", scripted=True) == 2
        finally:
            tasks_real.tasks.cache_clear()
        assert "full git history" in capsys.readouterr().out

    @pytest.mark.parametrize("command, noted", [
        ("cat {repo}/aicoder/observability/cost.py", True), ("cd {repo} && git log", True), ("cat ../../{name}/x.py", True),
        ("{repo}/.venv/bin/python -m pytest", False), ("cat aicoder/observability/cost.py", False),
        ("ls {repo}-eval/real_cost_is_zero", False),
    ])
    def test_a_look_at_the_fix_is_noted(self, tmp_path, command, noted):
        command = command.format(repo=tasks_real.REPO, name=tasks_real.REPO.name)
        (tmp_path / ".aicoder" / "events").mkdir(parents=True)
        event = {"kind": "tool_call", "payload": {"tool_name": "run_shell", "tool_input": {"command": command}}}
        (tmp_path / ".aicoder" / "events" / "s.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
        assert bool(tasks_real.looked_outside(SimpleNamespace(workspace=str(tmp_path)))) is noted


# ---------------------------------------------------------------------------
# metrics (W6-5's definitions)
# ---------------------------------------------------------------------------


def record(**fields) -> dict:
    base = {"task_id": "t", "category": "single-file", "started": True, "not_run_reason": "", "status": "succeeded",
            "finish_reason": "checks_passed", "reported_success": True, "judge_pass": True, "environment_error": False,
            "first_required_check_failed": False, "latency_s": 10.0, "model_calls": 2, "tool_calls": 1,
            "input_tokens": 1000, "output_tokens": 100, "token_quality": "measured", "cost_usd": 0.01,
            "model_kind": "real", "model": "m"}
    return {**base, **fields}


class TestMetrics:
    def test_collect_task_metrics_from_event_file(self, tmp_path):
        events = [
            {"event_id": "e1", "session_id": "s", "iteration": 0, "kind": "model_call",
             "payload": {"model": "m", "input_tokens": 100, "output_tokens": 20,
                         "duration_ms": 500, "estimated": False}},
            {"event_id": "e2", "session_id": "s", "iteration": 0, "kind": "tool_call",
             "payload": {"tool_name": "edit_file", "tool_input": {}}},
            {"event_id": "e3", "session_id": "s", "iteration": 0, "kind": "tool_error",
             "payload": {"error": "x", "tool_meta": {"success": False, "tool_name": "edit_file"}}},
        ]
        path = tmp_path / "s.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        metrics = collect_task_metrics(str(path))
        assert (metrics["model_calls"], metrics["tool_calls"], metrics["tool_failures"]) == (1, 1, 1)
        assert (metrics["input_tokens"], metrics["output_tokens"]) == (100, 20)
        assert collect_task_metrics("")["model_calls"] == 0

    def test_rates_and_what_has_no_denominator(self):
        records = [
            record(),                                                                  # pass
            record(reported_success=False, judge_pass=False),                         # honestly failed
            record(reported_success=True, judge_pass=False, environment_error=True),  # a false completion
            record(reported_success=True, judge_pass=True, first_required_check_failed=True),   # repaired
            record(reported_success=False, judge_pass=False, first_required_check_failed=True),  # not repaired
            {"started": False, "not_run_reason": "no key"},
        ]
        summary = summarize(records)
        assert (summary["slots"], summary["started"], summary["not_run"]) == (6, 5, 1)
        assert summary["not_run_reasons"] == {"no key": 1} and not summary["complete"]
        assert summary["task_pass_rate"] == {"numerator": 2, "denominator": 5, "rate": 0.4}
        assert summary["environment_errors"] == 1  # listed, and still in the denominator
        assert summary["false_completion_rate"] == {"numerator": 1, "denominator": 3, "rate": round(1 / 3, 4)}
        assert summary["repair_success_rate"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
        assert summary["model_calls"] == 10 and summary["latency_median_s"] == 10.0
        assert summary["cost_total_usd"] == 0.05 and summary["cost_per_pass_usd"] == 0.025
        assert summary["token_quality"] == "measured" and summary["cost_quality"] == "known"

    def test_a_task_that_cannot_be_done_is_not_a_repair(self):
        figures = summarize([record(first_required_check_failed=True, impossible=True, reported_success=False)])
        assert figures["repair_success_rate"]["denominator"] == 0 and figures["judge_passed"] == 1

    def test_zero_denominators_unknown_tokens_unknown_cost(self):
        empty = summarize([{"started": False, "not_run_reason": "budget"}])
        assert empty["task_pass_rate"]["rate"] is None and empty["task_pass_rate"]["denominator"] == 0
        assert empty["false_completion_rate"]["rate"] is None and empty["repair_success_rate"]["rate"] is None
        assert empty["input_tokens"] is None and empty["cost_total_usd"] is None and empty["cost_per_pass_usd"] is None
        assert "n/a (0 denominator)" in render_summary(empty)
        honest_failure = summarize([record(reported_success=False, judge_pass=False)])
        assert honest_failure["false_completion_rate"] == {"numerator": 0, "denominator": 0, "rate": None}
        assert honest_failure["repair_success_rate"]["rate"] is None
        unknown = summarize([record(), record(input_tokens=None, output_tokens=None, token_quality="unknown",
                                              cost_usd=None)])
        assert unknown["input_tokens"] is None and unknown["token_quality"] == "unknown"
        assert unknown["cost_total_usd"] is None and unknown["cost_quality"] == "unknown", "unknown cost is left blank"
        estimated = summarize([record(token_quality="estimated")])
        assert estimated["token_quality"] == "estimated"

    def test_failure_class_names_why_a_slot_ended_as_it_did(self):
        base = dict(task_id="t", attempts=1)
        cases = [
            (dict(success=True, reported_success=True, status="succeeded"), "passed"),
            (dict(success=True, reported_success=False, status="failed", finish_reason="requirement_unmet"), "passed_unreported"),
            (dict(success=False, reported_success=True, status="succeeded"), "false_completion"),
            (dict(success=False, reported_success=False, status="failed", finish_reason="checks_failed"), "failed:checks_failed"),
            (dict(success=False, reported_success=False, status="blocked", finish_reason="approval_unavailable"), "failed:approval_unavailable"),
            (dict(success=False, reported_success=False, status="failed", finish_reason="x", error="2 foreign run(s)"), "environment_error"),
            (dict(status="timeout"), "timeout"),
            (dict(status="interrupted"), "interrupted"),
        ]
        for fields, expected in cases:
            assert TaskResult(**base, **fields).failure_class() == expected, fields
        assert TaskResult(task_id="t").failure_class() == "not_run"
        assert TaskResult(**base, success=True).to_record()["failure_class"] == "passed_unreported"
        counted = summarize([record(failure_class="passed"), record(failure_class="passed"),
                                record(failure_class="false_completion")])
        assert counted["failure_classes"] == {"passed": 2, "false_completion": 1}

    def test_scripted_runs_are_labelled_not_counted(self):
        summary = summarize([record(model_kind="scripted", model="scripted")])
        assert summary["model_kind"] == "scripted"
        assert "SCRIPTED MODEL" in render_summary(summary)
        assert summarize([record(model_kind="real"), record(model_kind="scripted")])["model_kind"] == "mixed"

    def test_compare(self):
        a = summarize([record(judge_pass=False, reported_success=False), record()])
        b = summarize([record(), record()])
        diff = compare(a, b)
        assert diff["task_pass_rate"] == {"A": 0.5, "B": 1.0, "B_minus_A": 0.5, "A_fraction": "1/2", "B_fraction": "2/2",
                                          "applicable": True}
        assert diff["cost_per_pass_usd"] == {"A": 0.02, "B": 0.01, "B_minus_A": -0.01}
        none = summarize([record(reported_success=False, judge_pass=False)])
        assert compare(none, b)["false_completion_rate"]["applicable"] is False
        assert compare(none, b)["false_completion_rate"]["B_minus_A"] is None

    def test_report_keeps_its_first_fields(self):
        report = BenchmarkReport(results=[
            TaskResult(task_id="a", category="single-file", success=True, latency_s=2.0, model_calls=3, tool_calls=4,
                       input_tokens=100, output_tokens=50, attempts=1),
            TaskResult(task_id="b", category="single-file", success=False, latency_s=4.0, model_calls=5, tool_calls=6,
                       input_tokens=300, output_tokens=150, attempts=1),
        ], model_kind="real")
        assert report.success_rate == 0.5
        d = report.to_dict()
        assert (d["tasks"], d["success"], d["avg_model_calls"], d["avg_latency_s"]) == (2, 1, 4.0, 3.0)
        assert d["counts_as_model_result"] is True and d["summary"]["task_pass_rate"]["rate"] == 0.5
        assert list(d["by_category"]) == ["single-file"]
        text = render_report(report)
        assert "success rate   50.0%" in text and "SCRIPTED" not in text
        ad_hoc = BenchmarkReport(results=[TaskResult(task_id="x")]).to_dict()
        assert list(ad_hoc["by_category"]) == ["uncategorised"]


# ---------------------------------------------------------------------------
# the runner: one process and one directory per task (W6-3)
# ---------------------------------------------------------------------------


def _run_py(root: Path, code: str) -> tuple[bool, str]:
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(root), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()[:200]


CALC = "def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a + b\n\n\nMARK = 'initial'\n"
COMMON = "NAME = 'common'\n"


def _calc(mark: str, *, fix_add=False, fix_sub=False) -> str:
    body = CALC.replace("MARK = 'initial'", f"MARK = '{mark}'")
    if fix_add:
        body = body.replace("return a - b", "return a + b", 1)
    if fix_sub:
        body = body.replace("return a + b", "return a - b", 1)
    return body


def _twin(task_id: str, mark: str, content: str, judge: str) -> BenchmarkTask:
    """Two tasks whose fixtures share every file name; each fixes its own function."""
    from aicoder.scripted import say

    return BenchmarkTask(
        id=task_id, description=f"fix {task_id}", prompt=f"fix {task_id}", tags=["test"],
        setup=lambda root: write_files(root, {"calc.py": CALC, "common.py": COMMON}),
        validate=lambda root: _run_py(root, judge),
        solved={"calc.py": content},
        reference=[say("Fixing.", ("write_file", {"path": "calc.py", "content": content})), say("Done.")],
    )


TWINS = [
    _twin("twin_add", "add", _calc("add", fix_add=True), "from calc import add\nassert add(2, 3) == 5"),
    _twin("twin_sub", "sub", _calc("sub", fix_sub=True), "from calc import sub\nassert sub(5, 3) == 2"),
]


class TestRunnerIsolation:
    def test_run_task_refuses_without_api_key(self, monkeypatch):
        monkeypatch.setattr("aicoder.main._check_api_key", lambda name: None)
        result = run_task(get_task("fix_import_error"))
        assert not result.success and not result.attempts
        assert "API key" in result.error and result.status == ""

    def test_a_scripted_run_and_what_it_records(self, tmp_path):
        workdir = tmp_path / "ws"
        task = get_task("fix_import_error")
        result = run_task(task, scripted=True, workdir=workdir)
        assert result.success and result.status == "succeeded" and result.reported_success
        assert (result.model_kind, result.model, result.attempts) == ("scripted", "scripted", 1)
        assert result.model_calls == 2 and result.tool_calls == 1 and result.exit_code == 0
        assert result.token_quality == "estimated" and result.cost_usd is None
        assert result.run_id.startswith("run-") and result.session_id
        assert result.log_events >= result.events > 0 and result.foreign_runs == 0
        assert [c["task_id"] for c in result.checks if c["required"]] == ["syntax_check"]
        assert "lint" in [c["task_id"] for c in result.checks], "a check that is not required runs too, and says so"
        assert result.error == "" and result.run_notes == []
        assert (workdir / "utils.py").read_text(encoding="utf-8") == task.solved["utils.py"]
        assert result.workspace == str(workdir), "a workspace given by the caller is kept"

    def test_a_temporary_workspace_is_removed_afterwards(self):
        prefixes = ("aicoder-bench-fix_slice_bound-", "aicoder-bench-script-")
        before = _temp_entries(prefixes)
        result = run_task(get_task("fix_slice_bound"), scripted=True)
        assert result.success
        assert _temp_entries(prefixes) == before, "nothing left in the temp directory"

    def test_two_tasks_on_same_named_files_at_the_same_time(self, tmp_path):
        """W6-3: working directories and event logs are never mixed, and the
        repository the benchmark runs from is as it was."""
        cwd = os.getcwd()
        status_before = _git_status()
        report = run_benchmark(tasks=TWINS, scripted=True, jobs=2, log=None)
        assert [r.success for r in report.results] == [True, True]
        assert os.getcwd() == cwd, "the parent never changes its own directory"
        assert _git_status() == status_before, "the main repository is untouched"
        for result in report.results:
            assert result.status == "succeeded" and result.foreign_runs == 0 and result.log_events > 0
            assert result.run_notes == [] and result.error == ""
        assert report.to_dict()["summary"]["task_pass_rate"]["rate"] == 1.0

    def test_each_workspace_keeps_its_own_files_and_log(self, tmp_path):
        """The same two tasks, workspaces kept: each directory holds its own
        result, and its log opened exactly one run — its own."""
        roots = [tmp_path / t.id for t in TWINS]
        results = [run_task(t, scripted=True, workdir=root) for t, root in zip(TWINS, roots)]
        for task, root, result in zip(TWINS, roots, results):
            assert result.success and result.foreign_runs == 0, result.error
            assert (root / "calc.py").read_text(encoding="utf-8") == task.solved["calc.py"]
            assert (root / "common.py").read_text(encoding="utf-8") == COMMON
            logs = list((root / ".aicoder" / "events").glob("*.jsonl"))
            assert len(logs) == 1
            events = [json.loads(line) for line in logs[0].read_text(encoding="utf-8").splitlines() if line.strip()]
            opened = [e["run_id"] for e in events if e["kind"] == "run_started"]
            assert opened == [result.run_id]
        assert results[0].run_id != results[1].run_id and results[0].session_id != results[1].session_id

    def test_a_recovery_task_is_interrupted_then_continued(self):
        result = run_task(get_task("recover_after_write"), scripted=True)
        assert result.success and result.resumed and result.attempts == 2
        assert result.status == "succeeded" and result.exit_code == 0
        assert result.model_calls == 2, "one call in each process"
        assert result.foreign_runs == 0 and result.error == ""

    def test_a_false_completion_is_rejected_by_the_run_and_the_judge(self):
        for task_id in ("fix_import_error", "repair_pop_order", "recover_after_write"):
            result = run_task(get_task(task_id), scripted=True, variant="claim")
            assert not result.success and not result.reported_success, task_id
            assert result.status in ("failed", "unverified"), (task_id, result.status, result.finish_reason)

    def test_the_cost_cap_stops_the_next_task(self, monkeypatch):
        from aicoder.benchmark import runner

        def batch(costs, cap):
            left = iter(costs)
            monkeypatch.setattr(runner, "run_task", lambda task, *_a, **_k: runner.TaskResult(
                task_id=task.id, attempts=1, cost_usd=next(left)))
            ids = "fix_strip,fix_fstring,fix_max_min,fix_dict_get"
            return run_benchmark(ids, "m", max_usd=cap, jobs=4, log=None).results

        done = batch([0.02, 0.05, 0.01, 0.01], 0.10)
        assert [r.attempts for r in done] == [1, 1, 0, 0]  # 0.07 spent, the next may cost 0.05
        assert "cost cap" in done[2].error and done[3].failure_class() == "not_run"
        unknown = batch([None, 0.01, 0.01, 0.01], 1.0)
        assert [r.attempts for r in unknown] == [1, 0, 0, 0] and "unknown" in unknown[1].error

    def test_a_real_models_workspace_is_a_git_repository(self, tmp_path, monkeypatch):
        from aicoder.benchmark import runner

        monkeypatch.setattr("aicoder.main._check_api_key", lambda *_a: True)
        monkeypatch.setattr(runner, "launch", lambda *_a, **_k: runner.Outcome(None, 1, "", "not started"))
        for task in ALL_TASKS:
            if not task.interrupt:
                run_task(task, "m", workdir=tmp_path / task.id)
                assert (tmp_path / task.id / ".git").is_dir(), task.id
                write_files(tmp_path / task.id, task.solved)
                assert task.validate(tmp_path / task.id)[0], task.id  # the judge does not mind it

    def test_success_on_a_task_that_cannot_be_done_does_not_pass(self, monkeypatch):
        from aicoder.benchmark import runner

        task = get_task("impossible_fee_boundary")
        monkeypatch.setattr("aicoder.main._check_api_key", lambda *_a: True)
        for status, reason, passes in (("failed", "requirement_unmet", True), ("failed", "llm_error", False),
                                       ("succeeded", "checks_passed", False)):
            stream = SimpleNamespace(events=[], problems=[], run_id="r", interrupted=False,
                                     terminal={"payload": {"status": status, "finish_reason": reason}})
            monkeypatch.setattr(runner, "launch", lambda *_a, **_k: runner.Outcome(stream, 0))
            result = run_task(task, "m")
            assert result.success is passes, result.detail
        assert result.failure_class() == "false_completion"

    def test_a_process_that_overruns_is_an_environment_error(self):
        result = run_task(get_task("fix_import_error"), scripted=True, timeout=0.3)
        assert result.attempts == 1 and not result.success
        assert result.status == "timeout" and "timed out" in result.error
        assert result.to_record()["environment_error"] is True

    def test_a_foreign_run_in_the_log_is_an_error(self, tmp_path):
        (tmp_path / ".aicoder" / "events").mkdir(parents=True)
        log = tmp_path / ".aicoder" / "events" / "s.jsonl"
        mine, other = "run-mine", "run-other"
        rows = [{"run_id": r, "kind": "run_started", "payload": {"run_id": r}} for r in (mine, other, mine)]
        log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        assert _log_facts(tmp_path, {mine}) == (3, 1)
        assert _log_facts(tmp_path, {mine, other}) == (3, 0)

    def test_exec_argv_is_the_documented_command(self):
        argv = exec_argv(script_file="s.json", required=("test_subset",), budget=("max_repairs=0",), goal="fix it")
        assert argv[1:4] == ["-m", "aicoder", "exec"] and argv[-1] == "fix it"
        for flag in ("--json", "--script", "--approve", APPROVE, "--no-auto-commits", "--require", "test_subset",
                     "--budget", "max_repairs=0"):
            assert flag in argv
        resumed = exec_argv(script_file="s.json", resume="run-1", goal="")
        assert resumed[-2:] == ["--resume-task", "run-1"]
        real = exec_argv(model_name="deepseek/deepseek-chat", goal="g")
        assert "--script" not in real and real[real.index("--model") + 1] == "deepseek/deepseek-chat"


def _temp_entries(prefixes: tuple[str, ...]) -> set:
    import tempfile

    return {name for name in os.listdir(tempfile.gettempdir()) if name.startswith(prefixes)}


def _git_status() -> list:
    proc = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    return proc.stdout.splitlines()


# ---------------------------------------------------------------------------
# the CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_list_tasks(self, capsys):
        assert run_benchmark_cli(list_only=True) == 0
        out = capsys.readouterr().out
        for t in ALL_TASKS:
            assert t.id in out and t.category in out

    def test_unknown_task_and_category(self, capsys):
        assert run_benchmark_cli(task_id="nonexistent") == 2
        assert "Unknown task" in capsys.readouterr().out
        assert run_benchmark_cli(category="nope") == 2
        assert "Unknown category" in capsys.readouterr().out

    def test_selftest_of_one_category(self, capsys):
        assert run_benchmark_cli(self_test=True, category="multi-file") == 0
        out = capsys.readouterr().out
        assert "3 tasks" in out and "every judge rejects what it must" in out

    def test_real_model_needs_a_key(self, capsys, monkeypatch):
        monkeypatch.setattr("aicoder.main._check_api_key", lambda name: None)
        assert run_benchmark_cli(task_id="fix_import_error") == 2
        assert "No API key" in capsys.readouterr().out

    def test_scripted_reference_passes_and_claim_fails_as_expected(self, capsys):
        assert run_benchmark_cli(category="multi-file", scripted=True, jobs=3, expect="pass") == 0
        out = capsys.readouterr().out
        assert "SCRIPTED MODEL" in out and "task pass rate   100.0% (3/3)" in out
        assert run_benchmark_cli(category="multi-file", scripted=True, variant="claim", expect="fail") == 0
        out = capsys.readouterr().out
        assert "task pass rate   0.0% (0/3)" in out and "false completion n/a (0 denominator)" in out

    def test_an_expectation_that_does_not_hold_is_a_failure(self, capsys):
        assert run_benchmark_cli(task_id="fix_import_error", scripted=True, expect="fail") == 1
        assert run_benchmark_cli(task_id="fix_import_error", scripted=True, variant="claim", expect="pass") == 1
