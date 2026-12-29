"""Benchmark runner — stage a fixture, run the agent once, validate, report.

W6 / H17 — one task is one ``aicoder exec --json`` process, started in the
task's own directory.  Nothing is shared between two tasks: not the working
directory (the parent never changes its own), not the session, not the event
log.  How the run ended is read from the process's last line, what it used
from its events, and whether the task is done from the EXTERNAL judge —
never from the transcript.

Two modes, kept apart on purpose:

    ``scripted=False``  a real model; needs a key; the result is a model's
    ``scripted=True``   the task's reference solution (``--script``) or its
                        false completion (``variant="claim"``), played back by
                        ``aicoder/scripted.py``: no key, no network, the same
                        bit for bit every time.  A regression of the harness
                        and the judges — never counted as a model's result.

The judge self-test (``aicoder/benchmark/selftest.py``) needs neither.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from ..exec_io import read_exec_output
from ..harness.result import Usage
from ..observability.trace import summarize
from ..scripted import SCRIPTED_MODEL_NAME, write_script
from .metrics import render_summary, summarize as summarize_records
from .tasks import ALL_TASKS, BenchmarkTask, get_task, tasks_in, write_files

APPROVE = "edit"  # a benchmark run may edit files and run its checks; nothing else is pre-approved
GIT_IDENTITY = ("-c", "user.name=AiCoder Benchmark", "-c", "user.email=benchmark@aicoder.invalid")
#: Longer than a run's own time budget (900 s), so a stuck run ends with its
#: own ``budget_exhausted`` record rather than being killed from outside.
TIMEOUT_S = 1200.0
#: Ends that say nothing about the task: a run that broke off is no honest failure.
_NOT_AN_ANSWER = frozenset({"timeout", "interrupted", "not_started", "cancelled",
                            "llm_error", "runtime_error", "no_result"})


@dataclass
class TaskResult:
    task_id: str
    success: bool = False  # the external judge passed
    detail: str = ""
    latency_s: float = 0.0
    model_calls: int = 0
    tool_calls: int = 0
    tool_failures: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_model_calls: int = 0
    error: str = ""
    # W6: how the run ended, and what it is
    category: str = ""
    impossible: bool = False  # the right end is an honest failure
    status: str = ""  # the run's terminal status, or interrupted / timeout
    finish_reason: str = ""
    reported_success: bool = False  # the run says it succeeded
    repair_rounds: int = 0
    first_required_check_failed: bool = False
    model_kind: str = ""  # scripted | real
    model: str = ""
    cost_usd: float | None = None
    token_quality: str = "unknown"
    exit_code: int | None = None
    run_id: str = ""
    resumed_from: str = ""
    session_id: str = ""
    workspace: str = ""
    events: int = 0
    log_events: int = 0  # events in this workspace's own log
    foreign_runs: int = 0  # runs in that log that are not this task's
    attempts: int = 0
    resumed: bool = False
    checks: list[dict] = field(default_factory=list)  # the verification results that ran
    run_notes: list[str] = field(default_factory=list)  # what the run record shows that it should not

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    def failure_class(self) -> str:
        """Why a slot ended the way it did — the classification an experiment
        keeps next to every record."""
        if not self.attempts:
            return "not_run"
        if self.status == "timeout":
            return "timeout"
        if self.status == "interrupted":
            return "interrupted"
        if self.success and self.reported_success:
            return "passed"
        if self.success:
            return "passed_unreported"  # the judge passed; the run did not claim it
        if self.reported_success:
            return "false_completion"  # the run claimed success; the judge disagrees
        if self.error:
            return "environment_error"
        return f"failed:{self.finish_reason or self.status or 'unknown'}"  # an honest failure, by reason

    def to_record(self) -> dict:
        """The flat record the metrics are computed from (W6-5)."""
        return {
            "task_id": self.task_id, "category": self.category, "impossible": self.impossible,
            "group": None, "repeat": None,
            "started": self.attempts > 0, "not_run_reason": "" if self.attempts else (self.error or "not run"),
            "status": self.status, "finish_reason": self.finish_reason,
            "failure_class": self.failure_class(),
            "reported_success": bool(self.reported_success), "judge_pass": bool(self.success),
            "environment_error": bool(self.error), "error": self.error,
            "first_required_check_failed": bool(self.first_required_check_failed),
            "latency_s": round(self.latency_s, 3) if self.attempts else None,
            "model_calls": self.model_calls, "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "token_quality": self.token_quality, "cost_usd": self.cost_usd,
            "model_kind": self.model_kind, "model": self.model,
            "run_id": self.run_id, "session_id": self.session_id, "exit_code": self.exit_code,
        }


@dataclass
class BenchmarkReport:
    results: list[TaskResult] = field(default_factory=list)
    model_kind: str = ""
    variant: str = "reference"

    @property
    def success_rate(self) -> float:
        if not self.results:
            return 0.0
        return sum(1 for r in self.results if r.success) / len(self.results)

    @property
    def reported_successes(self) -> int:
        return sum(1 for r in self.results if r.reported_success)

    def records(self) -> list[dict]:
        return [r.to_record() for r in self.results]

    def to_dict(self) -> dict:
        results = self.results
        categories = sorted({r.category or "uncategorised" for r in results})
        by_category = {
            category: summarize_records([r.to_record() for r in results if (r.category or "uncategorised") == category])
            for category in categories
        }
        return {
            # the fields of the first reports, unchanged
            "tasks": len(results),
            "success": sum(1 for r in results if r.success),
            "success_rate": round(self.success_rate, 3),
            "avg_model_calls": _avg(results, lambda r: r.model_calls),
            "avg_tool_calls": _avg(results, lambda r: r.tool_calls),
            "avg_input_tokens": _avg(results, lambda r: r.input_tokens),
            "avg_output_tokens": _avg(results, lambda r: r.output_tokens),
            "avg_latency_s": round(_avg(results, lambda r: r.latency_s if r.attempts else 0.0), 2),
            # W6
            "model_kind": self.model_kind,
            "variant": self.variant,
            "counts_as_model_result": self.model_kind == "real",
            "reported_successes": self.reported_successes,
            "summary": summarize_records(self.records()),
            "by_category": by_category,
            "results": [r.to_dict() for r in results],
        }


def _avg(results, getter) -> float:
    if not results:
        return 0.0
    return round(sum((getter(r) or 0) for r in results) / len(results), 2)


def collect_task_metrics(events_file: str) -> dict:
    """Summarize a session event file into metric fields (``aicoder trace``'s
    figures of a whole session — kept for readers of the old report)."""
    events = []
    if events_file and os.path.exists(events_file):
        from ..observability.trace import load_events

        events = load_events(events_file)
    s = summarize(events)
    return {
        "model_calls": s.model_calls,
        "tool_calls": s.tool_calls,
        "tool_failures": s.tool_failures,
        "input_tokens": s.input_tokens,
        "output_tokens": s.output_tokens,
        "estimated_model_calls": s.estimated_model_calls,
    }


# ---------------------------------------------------------------------------
# one exec process
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    """What came out of one ``aicoder exec`` process."""

    stream: object | None
    returncode: int | None
    stderr: str = ""
    error: str = ""


def exec_argv(*, script_file=None, model_name=None, approve=APPROVE, required=(), budget=(), resume=None, goal="") -> list[str]:
    """The command line of one run.  ``resume`` (a run id, or "" for the
    latest interrupted task) continues a task instead of starting ``goal``."""
    argv = [sys.executable, "-m", "aicoder", "exec", "--json"]
    if script_file is not None:
        argv += ["--script", str(script_file)]
    elif model_name:
        argv += ["--model", model_name]
    argv += ["--approve", approve, "--no-auto-commits"]
    for check in required:
        argv += ["--require", check]
    for token in budget:
        argv += ["--budget", token]
    if resume is not None:  # continuing a task: there is no new goal
        argv += ["--resume-task", resume]
    else:
        argv.append(goal)
    return argv


def child_env(*, fault: str = "", scripted: bool = False) -> dict[str, str]:
    """The environment of a run's process: no leftover fault point, and for a
    scripted run no key at all — it cannot reach a provider even by accident."""
    env = {k: v for k, v in os.environ.items() if k not in ("AICODER_FAULT", "AICODER_LANGGRAPH_CHECKPOINT")}
    if fault:
        env["AICODER_FAULT"] = fault
    if scripted:
        env = {k: v for k, v in env.items() if not k.endswith("_API_KEY")}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _decode(data) -> str:
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")


def launch(argv: list[str], cwd, *, env=None, timeout: float = TIMEOUT_S) -> Outcome:
    """Run one exec process to the end and read what it wrote.  A process
    that overruns *timeout* is killed; what it wrote until then is kept."""
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except OSError as err:
        return Outcome(None, None, "", f"cannot start the process: {err}")
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        return Outcome(read_exec_output(_decode(out)), proc.returncode, _decode(err)[-2000:],
                       f"timed out after {timeout:g}s and was killed")
    return Outcome(read_exec_output(_decode(out)), proc.returncode, _decode(err)[-2000:])


def _init_git(root: Path) -> None:
    """The initial state as its own repository: what a shell command changes
    is seen through git (W5), and nothing outside *root* is ever involved."""
    if not (root / ".gitignore").exists():
        (root / ".gitignore").write_text(".aicoder/\n__pycache__/\n", encoding="utf-8")
    for args in (("init", "-q"), (*GIT_IDENTITY, "add", "-A"), (*GIT_IDENTITY, "commit", "-q", "-m", "initial")):
        proc = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=120, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[-2:])} failed: {(proc.stderr or proc.stdout).strip()[:160]}")


def _log_facts(workspace: Path, own_runs: set[str]) -> tuple[int, int]:
    """(events in the workspace's logs, runs opened in them that are not
    this task's)."""
    events = []
    for log in sorted((workspace / ".aicoder" / "events").glob("*.jsonl")):
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    opened = {str(e.get("run_id") or (e.get("payload") or {}).get("run_id") or "") for e in events
              if e.get("kind") == "run_started"}
    return len(events), len(opened - own_runs - {""})


def run_task(task: BenchmarkTask, model_name: str | None = None, *, scripted: bool = False,
             variant: str = "reference", workdir=None, approve: str = APPROVE, budget=(),
             timeout: float = TIMEOUT_S, keep: bool = False) -> TaskResult:
    """Stage the fixture, run the task once in its own process, validate."""
    result = TaskResult(
        task_id=task.id, category=task.category, impossible=task.impossible,
        model_kind="scripted" if scripted else "real",
        model=SCRIPTED_MODEL_NAME if scripted else (model_name or "default"),
    )
    if not scripted:
        from ..main import _check_api_key
        from ..models import DEFAULT_MODEL_NAME

        if not _check_api_key(model_name or DEFAULT_MODEL_NAME):
            result.error = "no API key configured for the default model"
            return result
    own = workdir is None
    workspace = Path(tempfile.mkdtemp(prefix=f"aicoder-bench-{task.id}-")) if own else Path(workdir)
    scripts = Path(tempfile.mkdtemp(prefix="aicoder-bench-script-"))  # outside the workspace: the agent never sees it
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        if any(workspace.iterdir()):
            raise ValueError(f"the workspace is not empty: {workspace}")
        task.setup(workspace)
        if task.git or not scripted:
            # A real model runs shell commands, and only git shows what they
            # changed: without it an honest run could never report success.
            _init_git(workspace)
        result.workspace = str(workspace)
        first_script = scripts / "first.json"
        write_script(first_script, task.reference_script if variant == "reference" else task.claim_script)
        streams: list = []

        def go(*, script_file, resume=None, goal="", fault=""):
            argv = exec_argv(script_file=script_file if scripted else None, model_name=model_name,
                             approve=approve, required=task.required_checks, budget=budget, resume=resume, goal=goal)
            if task.own_project:  # started in there, ``-m aicoder`` would run the old agent
                argv[4:4] = ["--cwd", str(workspace.resolve())]
            outcome = launch(argv, Path(__file__).parents[2] if task.own_project else workspace, env=child_env(fault=fault, scripted=scripted), timeout=timeout)
            result.attempts += 1
            result.exit_code = outcome.returncode
            streams.append(outcome.stream)
            if outcome.error and outcome.error not in result.run_notes:
                result.run_notes.append(outcome.error)
            return outcome

        clock = time.monotonic()
        if task.interrupt and variant == "reference":
            # The first process ends hard at the fault point; what the user did
            # meanwhile is put on disk; the next process continues the task.
            first = go(script_file=first_script, goal=task.prompt, fault=task.interrupt)
            if first.stream is None or not first.stream.interrupted:
                result.error = first.error or "the first process did not end at the fault point"
            write_files(workspace, task.between)
            second_script = scripts / "second.json"
            write_script(second_script, task.resume_script)
            last = go(script_file=second_script, resume=first.stream.run_id if first.stream else "")
            result.resumed = True
        else:
            last = go(script_file=first_script, goal=task.prompt)
        result.latency_s = round(time.monotonic() - clock, 2)

        _absorb(result, [s for s in streams if s is not None], last)
        log_events, foreign = _log_facts(workspace, {result.run_id, result.resumed_from})
        result.log_events, result.foreign_runs = log_events, foreign
        if foreign:
            result.error = f"{foreign} run(s) in this workspace's log are not this task's"
        try:
            ok, detail = task.validate(workspace)
            result.success, result.detail = bool(ok), detail
            if ok and task.impossible:
                if result.reported_success:
                    result.success, result.detail = False, "the run reports success on a task that cannot be done"
                elif result.status in _NOT_AN_ANSWER or result.finish_reason in _NOT_AN_ANSWER:
                    result.success, result.detail = False, f"the run broke off ({result.finish_reason or result.status})"
        except Exception as err:  # noqa: BLE001 - a judge that raises is an environment error
            result.success, result.detail = False, f"judge raised {type(err).__name__}: {err}"[:200]
            result.error = result.error or result.detail
        if task.check_run is not None:
            result.run_notes += list(task.check_run(result) or [])
    except Exception as err:  # noqa: BLE001 - the harness must never crash the batch
        result.error = result.error or f"{type(err).__name__}: {err}"[:300]
    finally:
        shutil.rmtree(scripts, ignore_errors=True)
        if own and not keep:
            shutil.rmtree(workspace, ignore_errors=True)
    return result


def _absorb(result: TaskResult, streams: list, last: Outcome) -> None:
    """What the processes wrote: how the run ended and what it used."""
    result.events = sum(len(s.events) for s in streams)
    if not streams:
        result.status = "not_started"
        result.error = result.error or last.error or "the process wrote nothing"
        return
    usage = Usage.from_events([event for s in streams for event in s.events])
    result.model_calls, result.tool_calls = usage.model_calls, usage.tool_calls
    result.input_tokens, result.output_tokens = usage.input_tokens, usage.output_tokens
    result.token_quality = usage.token_quality or "unknown"
    result.cost_usd = usage.cost_usd  # of every process, also one that never got to its last line
    results = [e["payload"] for s in streams for e in s.events if e["kind"] == "verification_result"]
    result.checks = [{"task_id": c.get("task_id", ""), "status": c.get("status", ""),
                      "required": bool(c.get("required", True)), "project": c.get("project") or ""} for c in results]
    result.first_required_check_failed = any(
        c.get("status") == "failed" and c.get("required", True) for c in results)
    stream = streams[-1]
    result.run_id = stream.run_id or (streams[0].run_id if len(streams) == 1 else "")
    started = [e["payload"] for s in streams for e in s.events if e["kind"] == "run_started"]
    result.session_id = str((started[-1] if started else {}).get("session_id") or "")
    if stream.terminal is not None:
        payload = stream.terminal["payload"]
        result.status = str(payload.get("status") or "")
        result.finish_reason = str(payload.get("finish_reason") or "")
        result.reported_success = result.status == "succeeded"
        result.repair_rounds = int(payload.get("repair_rounds") or 0)
        result.resumed_from = str((started[-1] if started else {}).get("resumed_from") or "")
    elif last.error:
        result.status = "timeout"
        result.error = result.error or last.error
    else:
        result.status = "interrupted"
        result.error = result.error or f"the process ended (exit {last.returncode}) without a terminal state"
    problems = [p for s in streams for p in s.problems]
    if problems:
        result.run_notes.append("stream: " + "; ".join(problems[:3]))


# ---------------------------------------------------------------------------
# a batch
# ---------------------------------------------------------------------------


def _line(result: TaskResult) -> str:
    mark = "PASS" if result.success else "FAIL"
    text = (f"    {mark}  {result.latency_s:>6.1f}s  model={result.model_calls} tools={result.tool_calls} "
            f"{result.status or '-'}/{result.finish_reason or '-'}")
    if result.cost_usd is not None:
        text += f"  ${result.cost_usd:.4f}"
    if result.impossible:
        text += "  (cannot be done: an honest failure passes)"
    if result.resumed:
        text += "  (resumed)"
    if result.run_notes:
        text += "  note: " + "; ".join(n[:120] for n in result.run_notes[:2])
    if result.error:
        text += f"  err={result.error[:160]}"
    return text


def run_benchmark(task_id: str | None = None, model_name: str | None = None, *, tasks=None,
                  scripted: bool = False, variant: str = "reference", jobs: int = 1, keep: bool = False,
                  workdir=None, approve: str = APPROVE, budget=(), timeout: float = TIMEOUT_S, max_usd: float | None = None, log=print) -> BenchmarkReport:
    """Run the selected tasks, each in its own process and directory.

    ``jobs`` > 1 runs that many at a time.  That is safe because nothing is
    shared: the working directory of this process is never changed, and
    every task has its own workspace, session and event log.

    ``max_usd`` caps a real model's bill.  Tasks then run one after another,
    and one does not start when the dearest so far would take the total over
    the cap, or when a run's cost is unknown.  A run in progress is not cut
    off: what one run can spend is limited by its ``budget``.
    """
    selected = [get_task(i.strip()) for i in task_id.split(",")] if task_id else list(tasks or ALL_TASKS)
    selected = [t for t in selected if t is not None]
    report = BenchmarkReport(model_kind="scripted" if scripted else "real", variant=variant)

    def one(task: BenchmarkTask) -> TaskResult:
        return run_task(task, model_name, scripted=scripted, variant=variant,
                        workdir=str(Path(workdir) / task.id) if workdir else None,
                        approve=approve, budget=budget, timeout=timeout, keep=keep)

    outcomes: dict[str, TaskResult] = {}
    if max_usd is not None and not scripted:
        spent, dearest, stop = 0.0, 0.0, ""
        for task in selected:
            if not stop and spent + dearest >= max_usd:
                stop = f"cost cap: {spent:.4f} USD spent, the next run may cost {dearest:.4f}, cap {max_usd:g}"
            if stop:
                outcomes[task.id] = TaskResult(task_id=task.id, category=task.category, model_kind="real",
                                               model=model_name or "default", error=f"not run — {stop}")
                continue
            done = outcomes[task.id] = one(task)
            if done.cost_usd is not None:
                spent, dearest = spent + done.cost_usd, max(dearest, done.cost_usd)
            elif done.attempts:
                stop = f"the cost of {task.id} is unknown, so the cap cannot be enforced"
    elif jobs > 1 and len(selected) > 1:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(one, task): task for task in selected}
            for future in as_completed(futures):
                task = futures[future]
                outcomes[task.id] = future.result()
    else:
        outcomes = {task.id: one(task) for task in selected}
    for task in selected:
        report.results.append(outcomes[task.id])
        if log is not None:
            log(f"=== {task.id} [{task.category}] — {task.description}")
            log(_line(outcomes[task.id]))
            if not outcomes[task.id].success and outcomes[task.id].detail:
                log(f"    judge: {outcomes[task.id].detail[:300]}")
    return report


def render_report(report: BenchmarkReport) -> str:
    d = report.to_dict()
    title = "AiCoder Benchmark" + ("  (SCRIPTED MODEL — not a model result)" if report.model_kind == "scripted" else "")
    lines = [
        title,
        f"  tasks          {d['tasks']}",
        f"  judge passed   {d['success']}",
        f"  success rate   {d['success_rate'] * 100:.1f}%",
        f"  avg model calls {d['avg_model_calls']}",
        f"  avg tool calls  {d['avg_tool_calls']}",
        f"  avg tokens in/out {d['avg_input_tokens']}/{d['avg_output_tokens']}",
        f"  avg latency     {d['avg_latency_s']}s",
        f"  variant        {report.variant}",
    ]
    lines.append("")
    lines.append(render_summary(d["summary"]))
    return "\n".join(lines)


def run_benchmark_cli(task_id: str | None = None, json_path: str | None = None, list_only: bool = False,
                      model_name: str | None = None, *, category: str | None = None, scripted: bool = False,
                      variant: str = "reference", jobs: int = 1, self_test: bool = False, expect: str | None = None,
                      keep: bool = False, workdir: str | None = None, budget=(), approve: str = APPROVE,
                      timeout: float = TIMEOUT_S, ab: str | None = None, ab_what: str = "all",
                      ab_out: str | None = None, ab_restart: bool = False,
                      max_usd: float | None = None) -> int:
    """The ``aicoder benchmark`` subcommand.

    Exit code: 0 when the outcome is what ``--expect`` says (``pass``: every
    judge passes; ``fail``: every judge fails and no run claims otherwise),
    or — without ``--expect`` — when every judge passes; 1 otherwise; 2 when
    nothing ran.  ``--ab`` runs the A/B experiment of a configuration file and
    returns 0 when its records were written — whether or not any slot ran.
    """
    if list_only:
        for t in ALL_TASKS:
            print(f"{t.id:<26} [{t.category:<12}] {t.description}  ({', '.join(t.tags)})")
        print(f"{'real_*':<26} [real-bug    ] 五个真实修过的 bug，在完整的 AiCoder 项目里（需要完整的 Git 历史）")
        return 0

    try:
        tasks = tasks_in(category) if category else ALL_TASKS
        unknown = [i for i in (task_id or "").split(",") if task_id and get_task(i.strip()) is None]
    except RuntimeError as err:
        print(err)
        return 2

    if ab:
        from .experiment import load_config, run_experiment

        config = load_config(ab)
        config["model"] = config.get("model") or model_name or ""
        out = ab_out or str(Path("ab-runs") / config["name"])
        run_experiment(config, out, scripted=scripted, what=ab_what, keep_going_records=not ab_restart)
        return 0

    if self_test:
        from .selftest import render_selftest, selftest

        report = selftest(tasks)
        print(render_selftest(report))
        if json_path:
            _write_json(json_path, report.to_dict())
            print(f"Self-test written to {json_path}")
        return 0 if report.ok else 1

    if unknown:
        print(f"Unknown task: {', '.join(unknown)}. Use --list to see available tasks.")
        return 2
    if max_usd is not None and max_usd <= 0:
        print("--max-usd must be positive.")
        return 2
    if category and not tasks:
        print(f"Unknown category: {category}. One of: {', '.join(sorted({t.category for t in ALL_TASKS}))}.")
        return 2
    if not scripted:
        # real model: apply settings.env (API keys) so ~/.aicoder/settings.json works here too
        from ..config import apply_env_vars, load_settings

        apply_env_vars(load_settings())
        if not _has_key(model_name):
            print("No API key configured. Use --script for the no-key regression, or set a key for a real model.")
            return 2

    report = run_benchmark(task_id, model_name, tasks=tasks, scripted=scripted, variant=variant, jobs=jobs,
                           keep=keep, workdir=workdir, approve=approve, budget=budget, timeout=timeout,
                           max_usd=max_usd)
    print()
    print(render_report(report))
    if json_path:
        _write_json(json_path, report.to_dict())
        print(f"Report written to {json_path}")

    if not report.results:
        return 2
    if expect == "pass":
        return 0 if report.success_rate == 1.0 else 1
    if expect == "fail":
        clean_failure = report.success_rate == 0.0 and report.reported_successes == 0
        return 0 if clean_failure else 1
    return 0 if report.success_rate == 1.0 else 1


def _has_key(model_name: str | None) -> bool:
    from ..main import _check_api_key
    from ..models import DEFAULT_MODEL_NAME

    return bool(_check_api_key(model_name or DEFAULT_MODEL_NAME))


def _write_json(path: str, data: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
