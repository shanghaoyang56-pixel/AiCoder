"""``aicoder exec`` — one task, unattended, with a result a machine can read.

The same runtime the interactive CLI, the TUI and the benchmark use (W6 /
H16): the working directory is the workspace, the run is one attempt at the
goal, and how it ended is the ``RunResult`` on the last line of standard
output (see :mod:`aicoder.exec_io` for the stream and the exit codes).

    aicoder exec --json "fix the off-by-one in pager.py"
    aicoder exec --json --approve edit --budget max_repairs=0 "…"
    aicoder exec --json --script turn.json "…"          # no key, no network

What an unattended run may do is fixed here, by the command line alone:

    --approve ask     nothing that needs a confirmation is approved (default)
    --approve edit    file edits and every non-dangerous shell command
    --approve yolo    everything the security policy does not block outright
    --require CHECK   the checks the task must pass (repeatable)
    --budget N=V      the run's budget, as for ``/budget``
    --stop-file FILE  ask the run to stop by creating this file: it ends
                      ``cancelled`` at its next safe point (W7's task service)

A run that needs an approval ends ``blocked``; it never waits.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace

from .approval import ApprovalController, AutoApprovalSettings
from .exceptions import ConfigError
from .exec_io import EXIT_CODES, ExecIO, exit_code_for
from .harness.budget import RunBudget
from .harness.completion import TaskSpec
from .scripted import ScriptedModel, forbid_provider_calls, load_script

APPROVAL_TIERS = ("ask", "edit", "yolo")

#: Check ids a task may declare (``verification.planner`` plans these).
KNOWN_CHECKS: tuple[str, ...] = ("syntax_check", "lint", "type_check", "test_subset", "project_tests")


def add_exec_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "exec",
        help="非交互执行一个任务：标准输出每行一个 JSON 事件，最后一行是终态（供脚本、评测与任务服务调用）",
        description="Run one task unattended. With --json, standard output is one JSON event per line "
                    "and the last line is the run's terminal state; diagnostics go to standard error. "
                    "Exit code 0 only when the run succeeded.",
    )
    parser.add_argument("goal", nargs="?", default="", help="the task, in words")
    parser.add_argument("--json", action="store_true", help="JSON lines on stdout (the machine protocol)")
    parser.add_argument("--script", metavar="FILE",
                        help="answer from a recorded script instead of a model: no key, no network, "
                             "never counts as a model result")
    parser.add_argument("--approve", choices=APPROVAL_TIERS, default="ask", metavar="TIER",
                        help="what may run without a confirmation: ask (nothing — default), edit "
                             "(file edits and non-dangerous commands), yolo (everything)")
    parser.add_argument("--require", action="append", default=[], metavar="CHECK",
                        help="a check the task must pass before it counts as succeeded "
                             f"(repeatable; one of {', '.join(KNOWN_CHECKS)})")
    parser.add_argument("--budget", action="append", default=[], metavar="NAME=VALUE",
                        help="the run's budget, as for /budget (repeatable): max_model_calls, "
                             "max_tool_calls, max_repairs, max_seconds, max_stall_repeats")
    parser.add_argument("--cwd", metavar="DIR", help="the workspace (default: the current directory)")
    parser.add_argument("--resume-task", metavar="RUN_ID", nargs="?", const="",
                        help="continue the interrupted task RUN_ID (the latest one) instead of starting a new one")
    parser.add_argument("--stop-file", metavar="FILE",
                        help="a file whose existence asks the run to stop: it ends cancelled at its next safe point, "
                             "exit code 6 (for a caller that cannot signal the process)")
    # The five below exist on the root parser too.  ``SUPPRESS`` keeps this
    # parser from overwriting a value given BEFORE the subcommand
    # (``aicoder --model X exec …``) with a default of its own.
    parser.add_argument("--model", "-m", default=argparse.SUPPRESS,
                        help="model name (default: the settings file's)")
    parser.add_argument("--config", default=argparse.SUPPRESS,
                        help="settings file (default: ~/.aicoder/settings.json)")
    parser.add_argument("--no-git", action="store_true", default=argparse.SUPPRESS,
                        help="do not use Git: no baseline, no auto-commit")
    parser.add_argument("--no-auto-commits", action="store_true", default=argparse.SUPPRESS,
                        help="never commit, even after a success")
    parser.add_argument("--allow-test-changes", action="store_true", default=argparse.SUPPRESS,
                        help="the task is meant to alter existing tests; without this, a run that does "
                             "ends unverified even if every check passes (adding tests is always fine)")
    return parser


def approval_for(tier: str, saved: AutoApprovalSettings | None = None) -> ApprovalController:
    """The tiers of an unattended run, fixed by the command line.

    What the user saved counts only for the guards — the blocklist, the
    allowlist, the dangerous-command block.  Every auto-approval comes from
    *tier*, so a run never has more authority than its command line says,
    whatever ``~/.aicoder/approval_settings.json`` holds.
    """
    if tier not in APPROVAL_TIERS:
        raise ValueError(f"unknown approval tier {tier!r}; one of {', '.join(APPROVAL_TIERS)}")
    saved = saved or AutoApprovalSettings()
    return ApprovalController(AutoApprovalSettings(
        yolo=(tier == "yolo"),
        auto_approve_all=False,
        read_files=saved.read_files,
        edit_files=tier in ("edit", "yolo"),
        execute_safe_cmds=saved.execute_safe_cmds,
        execute_all_cmds=tier in ("edit", "yolo"),
        list_files=saved.list_files,
        search_files=saved.search_files,
        list_code_defs=saved.list_code_defs,
        block_dangerous_cmds=saved.block_dangerous_cmds,
        command_allowlist=list(saved.command_allowlist),
        blocklist=list(saved.blocklist),
    ))


def parse_budget(tokens: list[str], base: RunBudget) -> RunBudget:
    """``RunBudget`` with each ``name=value`` of *tokens* applied."""
    changes: dict = {}
    for token in tokens:
        name, sep, value = token.partition("=")
        if not sep or name not in RunBudget.__dataclass_fields__:
            raise ValueError(f"unknown budget setting {token!r}; name=value, one of "
                             f"{', '.join(RunBudget.__dataclass_fields__)}")
        if value.lower() in ("none", "default"):
            changes[name] = None
        else:
            try:
                changes[name] = float(value) if name == "max_seconds" else int(value)
            except ValueError:
                raise ValueError(f"not a number: {token!r}") from None
    try:
        return replace(base, **changes)
    except ValueError as err:
        raise ValueError(f"budget not accepted: {err}") from None


def run_exec(args, io: ExecIO | None = None) -> int:
    """The ``exec`` subcommand.  Returns the process exit code."""
    io = io or ExecIO(json_lines=getattr(args, "json", False))
    real_stdout = sys.stdout
    sys.stdout = io.log_sink  # anything anyone prints ends up in the log, never in the stream
    try:
        return _run(args, io)
    except KeyboardInterrupt:
        io.tool_warning("exec: interrupted")
        return exit_code_for("cancelled")
    except BrokenPipeError:  # the consumer went away
        return exit_code_for("failed")
    except (ConfigError, ValueError, OSError) as err:
        # nothing ran: no events, no terminal state
        io.tool_error(f"exec: {err}")
        return EXIT_CODES["usage"]
    except Exception:  # noqa: BLE001 - the consumer gets a code, not a traceback on stdout
        import traceback

        io.tool_error("exec: the run could not be completed\n" + traceback.format_exc())
        return EXIT_CODES["failed"]
    finally:
        sys.stdout = real_stdout


def _run(args, io: ExecIO) -> int:
    goal = str(getattr(args, "goal", "") or "").strip()
    resume = getattr(args, "resume_task", None)
    if not goal and resume is None:
        raise ValueError('give the task as an argument: aicoder exec [options] "<goal>"  (or --resume-task)')
    checks = tuple(dict.fromkeys(getattr(args, "require", []) or []))
    unknown = [check for check in checks if check not in KNOWN_CHECKS]
    if unknown:
        raise ValueError(f"unknown check(s) {', '.join(unknown)}; one of {', '.join(KNOWN_CHECKS)}")

    # Where: the workspace is --cwd, else the current directory.  This process
    # owns its working directory; nothing is changed back.
    root = os.path.abspath(getattr(args, "cwd", None) or os.getcwd())
    if not os.path.isdir(root):
        raise ValueError(f"--cwd is not a directory: {root}")
    os.chdir(root)

    # How the caller asks this run to stop (W7): the stop file.  It must be a
    # path in an existing directory — a path that can never appear would be
    # a run that can never be stopped, and that must not pass silently.
    stop_file = getattr(args, "stop_file", None)
    if stop_file:
        stop_file = os.path.abspath(stop_file)
        if os.path.isdir(stop_file) or not os.path.isdir(os.path.dirname(stop_file)):
            raise ValueError(f"--stop-file must be a path in an existing directory: {stop_file}")
        io.stop_file = stop_file
        io.tool_output(f"stop file: {stop_file} (creating it asks the run to stop)")

    # Who answers: a script, or a model that has a key.
    budget = RunBudget()
    edit_format = "whole"
    script = getattr(args, "script", None)
    if script:
        model = ScriptedModel(load_script(script))
        forbid_provider_calls()
        io.tool_output(f"model: scripted ({os.path.basename(script)})")
    else:
        from .config import apply_env_vars, load_settings
        from .main import _check_api_key
        from .models import DEFAULT_MODEL_NAME, Model

        settings = load_settings(getattr(args, "config", None))
        apply_env_vars(settings)
        # the root parser's default means "not given": the settings file decides
        name = getattr(args, "model", None)
        if not name or name == DEFAULT_MODEL_NAME:
            name = settings.default_model
        if not _check_api_key(name):
            raise ValueError(f"no API key configured for model {name!r} (set the key, or use --script)")
        model = Model(model_name=name)
        edit_format = settings.default_edit_format or "whole"
        budget = RunBudget.from_dict(settings.budget.model_dump(exclude_none=True))
        io.tool_output(f"model: {name}")
    budget = parse_budget(list(getattr(args, "budget", []) or []), budget)

    # The coder, wired the way the interactive CLI wires it.
    from .approval import load_approval_settings
    from .coders.base_coder import Coder
    from .repo import GitRepo
    from .session import new_session_id

    session_id = new_session_id()
    coder = Coder.create(
        main_model=model, edit_format=edit_format, io=io, session_id=session_id,
        auto_commits=not getattr(args, "no_auto_commits", False),
    )
    coder._approval = approval_for(getattr(args, "approve", "ask") or "ask", load_approval_settings())
    if not getattr(args, "no_git", False):
        try:
            coder.repo = GitRepo(io)  # the repository around the workspace, if there is one
        except (FileNotFoundError, ImportError):
            coder.repo = None
    coder.run_budget = budget
    coder.allow_test_changes = bool(getattr(args, "allow_test_changes", False))
    io.tool_output(f"workspace: {coder.root}")
    io.tool_output(f"approve: {getattr(args, 'approve', 'ask')}   budget: "
                   + ", ".join(f"{k}={v}" for k, v in budget.effective().items()))

    from .agent_runtime import _create_runtime

    runtime = _create_runtime(coder)
    if resume is not None:
        # stdout is the stream of the attempt that continues the task; the
        # questions a recovery may have are refused like every other one
        result = runtime.resume_task(resume)
        if result is None:
            raise ValueError("no interrupted task in this workspace to continue (aicoder tasks lists them)")
    else:
        result = runtime.run_turn(TaskSpec(goal=goal, required_checks=checks or None))
    io.ensure_terminal(result)
    if not io.json_lines:
        io.summary(result)
    if script:
        loaded = "litellm" in sys.modules
        io.tool_output("scripted run: no provider module was loaded" if not loaded
                       else "scripted run: WARNING — litellm is loaded; the guard is on its completion")
    return exit_code_for(result.status)
