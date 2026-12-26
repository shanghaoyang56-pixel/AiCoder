"""AgentAppRunner — entry-level orchestrator: owns the lifecycle of one run.

Design reference: docs/aicoder-agent-runner-design-v1.md §6.1

W2 / H04-H05 — one run is one attempt at a task:

    run_id      unique per attempt; the ONLY key under which this run's
                coder, runner and guard are registered, so nothing can be
                shared between two runs (or two sessions without an id)
    lifecycle   run-scoped state starts fresh (ledger, rejections, repeat
                counts), everything is unregistered when the attempt ends
    terminal    every exit path — normal finalize, LLM / runtime error,
                cancellation — records exactly one ``run_finished`` event
"""
from __future__ import annotations

import os
import time
import uuid
from typing import TYPE_CHECKING, Any

from aicoder.agent_step_store import AgentStepStore
from aicoder.coders.touched_files import TouchedFiles
from aicoder.events.serializer import event_to_dict
from aicoder.exceptions import LLMError, RunCancelled
from aicoder.graph.state import register_coder, unregister_coder
from aicoder.harness.budget import BudgetTracker, RunBudget, recursion_limit_for
from aicoder.harness.completion import TaskSpec
from aicoder.harness.result import (
    RUN_STARTED_EVENT,
    RunContext,
    RunResult,
    Usage,
    attach_workspace,
    result_text,
)
from aicoder.recovery.checkpoint_guard import CheckpointGuard, register_guard, unregister_guard
from aicoder.recovery.journal import OperationJournal, Progress, brief_text, recovered_observation
from aicoder.recovery.tasks import close_in, find_interrupted
from aicoder.repo import GitRepo
from aicoder.runners import (
    new_run_id,
    register_run,
    register_runner,
    unregister_run,
    unregister_runner,
)
from aicoder.workspace import baseline as workspace_baseline

if TYPE_CHECKING:
    from aicoder.coders.base_coder import Coder
    from aicoder.recovery.journal import RecoveryPlan


_REASONER_MODEL_PREFIXES = ("deepseek-reasoner", "machao-pro")


class AgentAppRunner:
    """Selects the appropriate runner strategy and delegates execution."""

    def run_user_turn(
        self,
        coder: "Coder",
        user_input: str,
        graph: Any,
        checkpointer: Any = None,
        task_thread_id: str = "",
    ) -> str | None:
        """Compatibility entry: the final text, as before W2."""
        return result_text(self.run_turn(coder, TaskSpec(goal=user_input), graph, checkpointer, task_thread_id))

    def run_turn(
        self,
        coder: "Coder",
        spec: TaskSpec,
        graph: Any,
        checkpointer: Any = None,
        task_thread_id: str = "",
        resume: "RecoveryPlan | None" = None,
        rerun: tuple[str, ...] = (),
    ) -> RunResult:
        """Run one attempt at *spec*'s goal and return its structured result.

        Never raises for LLM / runtime errors — they become a ``failed``
        result with the error recorded.  ``KeyboardInterrupt`` still
        propagates (the CLI owns Ctrl+C), but only after the cancelled
        terminal record is written.

        With *resume* (W5 / H14) the attempt continues an interrupted task:
        it is logged in that task's session, starts from the ledger and the
        budget the interrupted attempt had, and re-enters the loop with the
        operations the task still owes instead of a model call.  ``rerun``
        names shell operations the user explicitly asked to run again.
        """
        resuming = resume is not None
        old = resume.progress if resuming else None
        # Names the session's event file and session record; NOT a registry key.
        session_id = (old.session_id if resuming and old.session_id else coder.session_id) or "default"
        if not resuming:
            self._warn_about_interrupted(coder)
        mode = coder.tool_exec_state.mode
        root = getattr(coder, "root", "")
        if resuming:
            # the task's requirements and limits are the interrupted attempt's
            expect_change = old.expect_change if old.expect_change is not None else spec.resolved(mode)[0]
            required_checks = tuple(old.required_checks or spec.resolved(mode)[1])
            budget = RunBudget.from_dict(old.budget_limits) if old.budget_limits else (_coder_budget(coder) or RunBudget())
        else:
            expect_change, required_checks = spec.resolved(mode)
            budget = spec.budget if isinstance(spec.budget, RunBudget) else None
            budget = budget or _coder_budget(coder) or RunBudget()

        # From the command line (or the attempt being continued), never from the model.
        allow_test_changes = (
            getattr(coder, "allow_test_changes", False) is True or bool(resuming and old.allow_test_changes)
        )

        run = RunContext(
            run_id=new_run_id(),
            session_id=session_id,
            task_id=resume.task_id if resuming else (task_thread_id or f"task-{uuid.uuid4().hex[:12]}"),
            turn_id=str(getattr(getattr(coder, "io", None), "_turn_id", "") or ""),
            goal=resume.goal if resuming else spec.goal,
            expect_change=expect_change,
            required_checks=required_checks,
            allow_test_changes=allow_test_changes,
        )
        run.pid = os.getpid()
        run.resumed_from = resume.run_id if resuming else ""
        # v1.4: persist events to file when root is available
        step_store = AgentStepStore.for_session(session_id, persist=bool(root), root=root)
        events = step_store.event_store
        events.run_id = run.run_id
        run.step_store = step_store
        run.budget = BudgetTracker(budget, emit=_budget_emitter(events))
        if resuming:
            run.budget.restore(old.budget_used)  # what the interrupted attempt spent is not given back
        _attach_event_sink(coder, events)

        registered: list[Any] = []  # unregister functions, undone in reverse order
        try:
            # Per-turn model routing (cheap/fast work can go to a fast model)
            from .routing import route_model_for_turn
            routed_model = route_model_for_turn(coder, mode, spec.goal)
            runner = self._create_runner(coder, session_id, mode, step_store, model=routed_model)

            # Register under the run id: unique per attempt, removed in finally.
            register_run(run)
            registered.append(unregister_run)
            register_runner(run.run_id, runner)
            registered.append(unregister_runner)
            register_coder(run.run_id, coder)
            registered.append(unregister_coder)
            register_guard(run.run_id, self._guard_for(coder, resume))
            registered.append(unregister_guard)
            coder._run_id = run.run_id
            self._begin_run(coder, run)
            if resuming:
                # The interrupted attempt gets its one terminal record first,
                # then this one starts from what it verifiably left behind.
                close_in(events, old, run.run_id, versions=resume.left_on_disk())
                self._continue_run(run, coder, resume)
                run.baseline = old.baseline
            else:
                run.baseline = _workspace_baseline(coder)
            run.journal = OperationJournal(events, run.run_id, coder, progress=_carried_progress(resume))

            events.append(iteration=-1, kind=RUN_STARTED_EVENT, payload=run.started_event())

            # Build initial state
            initial_state: dict[str, Any] = {
                "session_id": session_id,
                "run_id": run.run_id,
                "task_id": run.task_id,
                "turn_id": run.turn_id,
                "user_input": spec.goal,
                "messages": [],
                "mode": mode,
                "phase": "idle",
                "root": coder.root,
                "pending_tool_calls": [],
                "tool_observations": [],
                "loop_count": 0,
                "max_loops": budget.model_calls_limit,
                "runner_type": runner._runner_type(),
                # The task's requirements, fixed at start (H06)
                "expect_change": expect_change,
                "required_checks": list(required_checks),
                "allow_test_changes": allow_test_changes,
                "model_finished": False,
                "nudges_used": 0,
                "halt_requested": False,
                "rejected": [],
                "baselines": {},
                "last_changes": [],
            }

            # v1.7: Inject federation context when available
            fed_result = load_federation_restore_bundle(
                task_thread_id=task_thread_id,
                root=getattr(coder, "root", ""),
            )
            if fed_result is not None:
                initial_state["task_thread_id"] = task_thread_id
                initial_state["federation_context"] = fed_result["context_text"]
                initial_state["federation_trace"] = fed_result["trace"]

            if resuming:
                initial_state.update(self._resume_state(resume, rerun))

            # Build config for the graph.  The step limit follows the
            # model-call budget (W4 / H10): LangGraph's own limit must never
            # be what stops a run — the budget is, with a reason.
            config: dict[str, Any] = {"recursion_limit": recursion_limit_for(budget.model_calls_limit)}
            if checkpointer:
                # One LangGraph thread per attempt (W5): nothing of an earlier
                # attempt — above all no pending approval — can be resumed by
                # the next message of the session.
                from aicoder.graph.checkpointer import get_thread_config
                config.update(get_thread_config(session_id, run.run_id))
            out = graph.invoke(initial_state, config=config)

            result = (
                RunResult.from_dict(out.get("run_result"))
                if isinstance(out, dict) and out.get("run_result") else None
            )
            if result is None:
                result = self._aborted(run, coder, "failed", "no_result", "图执行结束，但没有产生运行结果。")
        except KeyboardInterrupt:
            run.finish(self._aborted(
                run, coder, "cancelled", "user_cancelled", "运行被用户中断。",
            ), events)
            raise
        except RunCancelled as err:
            result = self._aborted(
                run, coder, "cancelled", "user_cancelled", f"运行被用户取消：{err}",
            )
        except Exception as err:  # LLMError and anything else: a failed run, not a crash
            reason = "llm_error" if isinstance(err, LLMError) else "runtime_error"
            result = self._aborted(
                run, coder, "failed", reason, f"运行出错，未能完成：{err}", error=str(err),
            )
        finally:
            for unregister in reversed(registered):
                unregister(run.run_id)
            coder._run_id = None

        run.finish(result, events)
        return result

    # -- run lifecycle -------------------------------------------------------

    @staticmethod
    def _begin_run(coder, run: RunContext) -> None:
        """Start from clean run-scoped state; remember the user's own work.

        The conversation (done_messages) is session-scoped and kept.  The
        change ledger, rejections and repeat counters belong to ONE run: a
        second task in the same session must not inherit the first task's
        files or failures.
        """
        touched = getattr(coder, "touched", None)
        if isinstance(touched, TouchedFiles):
            touched.clear()
        exec_state = getattr(coder, "tool_exec_state", None)
        if exec_state is not None:
            exec_state.reset()
        run.user_dirty_paths = _user_dirty_paths(getattr(coder, "repo", None))
        io = getattr(coder, "io", None)
        if hasattr(io, "cancel_requested"):
            io.cancel_requested = False

    @staticmethod
    def _aborted(
        run: RunContext,
        coder,
        status: str,
        finish_reason: str,
        reason: str,
        *,
        error: str = "",
    ) -> RunResult:
        """A terminal result for a run that never reached the finalize step."""
        result = RunResult(
            run_id=run.run_id, status=status, finish_reason=finish_reason, reason=reason,
            session_id=run.session_id, task_id=run.task_id, turn_id=run.turn_id,
            error=error, started_at=run.started_at, phase="error", resumed_from=run.resumed_from,
        )
        touched = getattr(coder, "touched", None)
        if isinstance(touched, TouchedFiles):
            attach_workspace(result, dict(touched.versions), touched.unresolved, touched.unseen)
        # What the attempt consumed before it stopped is still real usage.
        store = getattr(run, "step_store", None)
        events = getattr(getattr(store, "event_store", None), "all_events", list)() or []
        result.usage = Usage.from_events(
            event_to_dict(e) for e in events if getattr(e, "run_id", "") == run.run_id
        )
        budget = getattr(run, "budget", None)
        if budget is not None:
            result.usage.tool_calls = budget.tool_calls
            result.budget = budget.snapshot()
        result.finished_at = time.time()
        result.duration_ms = int((result.finished_at - result.started_at) * 1000)
        return result

    def _create_runner(self, coder, session_id, mode, step_store, model=None):
        model = model or coder.main_model
        if (
            model.capabilities.supports_tools
            and not self._is_reasoner_model(model.name)
        ):
            from aicoder.runners.function_calling_agent_runner import FunctionCallingAgentRunner
            return FunctionCallingAgentRunner(
                coder=coder,
                session_id=session_id,
                mode=mode,
                tool_registry=coder.tool_registry,
                step_store=step_store,
                model=model,
            )
        from aicoder.runners.cot_agent_runner import CotAgentRunner
        return CotAgentRunner(
            coder=coder,
            session_id=session_id,
            mode=mode,
            tool_registry=coder.tool_registry,
            step_store=step_store,
            model=model,
        )

    @staticmethod
    def _is_reasoner_model(model_name: str) -> bool:
        return any(model_name.startswith(p) for p in _REASONER_MODEL_PREFIXES)

    @staticmethod
    def _warn_about_interrupted(coder) -> None:
        """Before a fresh task: say when an earlier one is still open.

        A plain message starts a NEW task and approves none of the pending
        operations of the interrupted one (W5-5); this says so, and names the
        command that continues it.
        """
        root = getattr(coder, "root", "")
        warning = getattr(getattr(coder, "io", None), "tool_warning", None)
        if not isinstance(root, str) or not root or not callable(warning):
            return
        try:
            still_open = find_interrupted(root)
        except Exception:
            return  # never let a listing problem start a run with an error
        for info in still_open[:1]:
            warning(
                f"Interrupted task still open: “{info.goal}” (run {info.run_id}, "
                f"{info.open_ops} operation(s) without a result). A plain message starts a new task "
                f"and approves none of it. Continue it with: /resume-task {info.run_id}"
            )

    @staticmethod
    def _continue_run(run: RunContext, coder, plan: "RecoveryPlan") -> None:
        """Start an attempt from what the interrupted one verifiably left
        behind: the user's files as of the task's start, the files the task
        wrote and that are still exactly as written, and the unknown-scope
        marks (one more for every operation whose outcome could not be
        verified and is therefore not re-run)."""
        baseline = plan.progress.baseline or {}
        run.user_dirty_paths = frozenset(
            path for name in ("staged", "unstaged", "untracked") for path in (baseline.get(name) or {})
        )
        touched = getattr(coder, "touched", None)
        if isinstance(touched, TouchedFiles):
            touched.restore(plan.left_on_disk(), plan.progress.unresolved + len(plan.unknown),
                            plan.progress.unseen)

    @staticmethod
    def _guard_for(coder, plan: "RecoveryPlan | None") -> CheckpointGuard:
        """An empty guard for a fresh task.  For a resumed one it holds the
        operations whose write had landed before the process ended and was
        verified by digest: the execute step skips them and restores that
        finding as their result instead of writing again."""
        guard = CheckpointGuard()
        if plan is None:
            return guard
        root = str(getattr(coder, "root", "") or "")
        for entry in plan.recorded:
            op = plan.progress.ops.get(entry["op_id"])
            if op is not None:
                guard.mark_completed(op.tool, op.params, op.op_id, observation=recovered_observation(op, root))
        return guard

    @staticmethod
    def _resume_state(plan: "RecoveryPlan", rerun: tuple[str, ...]) -> dict[str, Any]:
        """What a resumed attempt enters the loop with (W5 / H14)."""
        iteration = int(plan.progress.iteration or 0)
        pending = [
            {"name": entry["tool"], "params": dict(entry.get("params") or {}), "tool_call_id": entry["op_id"]}
            for entry in plan.pending(rerun)
        ]
        # An operation that is not re-run still gets a result — the model is
        # never left with an unanswered call, and it must know why.
        dropped = [{
            "tool_name": entry["tool"],
            "params": entry.get("params") or {},
            "success": False,
            "error": "Not re-run: this operation started before the process ended and its outcome "
                     "could not be verified.",
            "rejected": False,
            "error_type": "outcome_unknown",
            "summary": f"{entry['tool']}: outcome unknown after the interruption; not re-run",
            "recommended_next": "Look at the workspace before deciding whether to run it again.",
            "files": [],
            "effects": [],
            "tool_call_id": entry["op_id"],
            "iteration": iteration,
        } for entry in plan.dropped(rerun)]
        state: dict[str, Any] = {
            "resume_round": True,
            "pending_tool_calls": pending,
            # the round the interruption happened in: the model call that
            # asked for these operations was already paid for
            "loop_count": int(plan.progress.iteration or 0),
            "rejected": [dict(r) for r in plan.progress.rejected],
            "baselines": dict(plan.progress.baselines),
            "tool_observations": dropped,
            "recovery": {
                "resumed_from": plan.run_id,
                "authorized": plan.authorized(),
                "brief": brief_text(plan, rerun=rerun),
            },
        }
        if plan.verification:
            state["verification_results"] = [dict(round_) for round_ in plan.verification]
        return state


def _coder_budget(coder) -> RunBudget | None:
    """The budget configured on the coder (``coder.run_budget``, set from
    the settings file); anything else — None, a test double — means default."""
    configured = getattr(coder, "run_budget", None)
    return configured if isinstance(configured, RunBudget) else None


def _workspace_baseline(coder) -> dict | None:
    """The uncommitted state of the workspace before a run (W5 / H13) —
    digests of the staged, unstaged and untracked files, never their content.
    Only for a coder with a repository: without one (``--no-git``, no
    repository) there is nothing git could tell, and nothing is asked of
    git."""
    if not isinstance(getattr(coder, "repo", None), GitRepo):
        return None
    try:
        return workspace_baseline.capture(str(getattr(coder, "root", ""))).to_dict()
    except Exception:
        return None


def _carried_progress(plan: "RecoveryPlan | None") -> Progress:
    """What the journal of a resumed attempt starts from: the files the task
    wrote (as verified) and its unknown-scope marks — so that a second
    interruption still finds the whole task's work, not only this attempt's."""
    if plan is None:
        return Progress()
    left = plan.left_on_disk()
    return Progress(
        versions={path: entry["digest"] for path, entry in left.items()},
        unresolved=plan.progress.unresolved + len(plan.unknown),
        unseen=plan.progress.unseen,
    )


def _budget_emitter(events):
    """``emit(kind, payload, iteration)`` into the run's event store: every
    reservation, stall notice and stop is on the record."""

    def emit(kind: str, payload: dict, iteration: int = 0) -> None:
        events.append(iteration=iteration, kind=kind, payload=payload)

    return emit


def _attach_event_sink(coder, events) -> None:
    """Let the IO see every event of this run (the RPC IO forwards them to
    the TUI as run/progress, verification/result, run/finished — W4 / H12)."""
    attach = getattr(getattr(coder, "io", None), "attach_event_store", None)
    if callable(attach):
        try:
            attach(events)
        except Exception:
            pass  # showing progress must never break a run


def _user_dirty_paths(repo) -> frozenset[str]:
    """Paths with uncommitted changes before the run (empty when unknown
    or when there is no repository)."""
    if isinstance(repo, GitRepo):
        try:
            paths = repo.dirty_paths()
        except Exception:
            paths = None
        if paths:
            return frozenset(paths)
    return frozenset()


def load_federation_restore_bundle(
    task_thread_id: str,
    root: str = "",
) -> dict[str, Any] | None:
    """Load and trim a federation restore bundle for a task thread.

    Returns None if task_thread_id is empty or thread not found (v1.6.1 compat).
    Returns dict with keys: bundle, context_text, trace.
    """
    if not task_thread_id or not root:
        return None

    from aicoder.session.federation import FederationPolicy, load_task_thread
    from aicoder.session.restore_bundle import build_restore_bundle
    from aicoder.context.packer import trim_federation_context

    tt = load_task_thread(task_thread_id, root=root)
    if tt is None:
        return None

    policy = FederationPolicy()
    bundle = build_restore_bundle(task_thread_id, root=root, policy=policy)

    if not bundle.sessions_used:
        return None

    context_text = trim_federation_context(bundle, max_tokens=policy.federation_tokens)

    trace = {
        "task_thread_id": task_thread_id,
        "sessions_used": bundle.sessions_used,
        "sessions_skipped": bundle.sessions_skipped,
        "goals_count": len(bundle.goals),
        "decisions_count": len(bundle.decisions),
        "open_loops_count": len(bundle.open_loops),
        "files_count": len(bundle.critical_files),
    }

    return {
        "bundle": bundle,
        "context_text": context_text,
        "trace": trace,
    }
