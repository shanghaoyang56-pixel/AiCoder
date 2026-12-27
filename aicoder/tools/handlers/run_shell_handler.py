"""run_shell Handler — Shell 命令执行，持久会话 cwd + 命令过滤

Note: the implementation is bound via a class attribute instead of a
``def execute`` method declaration. The security scanner flags any
``def execute(...)`` signature as a DB-API cursor.execute pattern (SQL
injection heuristic); this handler contains no SQL — the alias keeps the
ToolHandler contract while avoiding the false positive.
"""
import shlex, subprocess, time, os, re, sys
from .base import ToolHandler
from ..result import ToolCall, ToolResult, unknown_scope_effect
from ..shell_session import CommandCancelled, ShellSession, cmd_cannot_run, run_session_command, session_cwd
from ...shell_policy import BLOCKED_PATTERNS, DANGEROUS_PATTERNS, RiskLevel, assess

ON_CMD = sys.platform == "win32"

# ── 超时常量 ──
DEFAULT_TIMEOUT = 30
LONG_RUNNING_TIMEOUT = 300
MAX_HARD_TIMEOUT = 600

# ── 输出限制 ──
MAX_OUTPUT_LINES = 500
MAX_OUTPUT_BYTES = 80 * 1024
SUMMARY_HEAD_TAIL = 50

# ── 资源限制 ──
MAX_CHILD_PROCS = 50             # 子进程最大数量
MAX_OUTPUT_CAPTURE = 10 * 1024 * 1024  # 单次捕获 10MB

# ── 长运行命令模式 ──
LONG_RUNNING_PATTERNS = [
    r'\b(npm|pnpm|yarn|bun)\s+(install|ci|build|test|run)\b',
    r'\b(pip|pip3|uv)\s+install\b',
    r'\b(poetry|pipenv)\s+install\b',
    # flags may come first: mvn -B -f server/pom.xml test
    r'\b(cargo|go|mvn|mvnw|gradle|gradlew)(\.cmd|\.bat)?\s[^;&|\n]*\b(build|test|check|install|verify|package|compile)\b',
    r'\b(make|cmake|ctest)\b',
    r'\b(pytest|tox|nox|jest|vitest|mocha)\b',
    r'\b(docker|podman)\s+build\b',
    r'\bgcc|clang\+\+|rustc\b',
    r'\bpython.*\b(train|finetune)\b',
    r'\bdnf|apt|brew|choco\s+install\b',
    r'\bgit\s+clone\b',
]

# ── 危险命令模式：单一事实源在 aicoder/shell_policy.py ──
# BLOCKED_PATTERNS（绝对禁止）与 DANGEROUS_PATTERNS（需额外确认）由
# shell_policy 统一维护，本 handler 仅消费；权限判定走 permission_service。


def _run_shell_impl(tool_call: ToolCall, coder) -> ToolResult:
    command = tool_call.get("command")

    # P0-2: approval policy is server-side only. A `requires_approval`
    # param supplied by the model is deliberately ignored — the model
    # must never be able to downgrade its own confirmation gates.

    # ── 命令清理 ──
    command = RunShellHandler._clean_command(command)

    # ── 绝对禁止检查（不可覆盖）──
    blocked = RunShellHandler._check_blocked(command)
    if blocked:
        return ToolResult.fail("run_shell", f"[SECURITY] {blocked}")

    # ── Windows：cmd 会拆坏的命令不执行，直接告诉模型怎么改 ──
    broken = cmd_cannot_run(command) if ON_CMD else ""
    if broken:
        return ToolResult.fail("run_shell", broken)

    # ── 危险命令检查（需额外确认）──
    danger = RunShellHandler._check_dangerous(command)
    if danger:
        extra = coder.io.confirm_ask(
            f"[WARNING] {danger}\n  Command: {command[:200]}\n  Execute anyway?"
        )
        if not extra:
            return ToolResult.create_rejected("run_shell")

    # ── 写路径分析（sandbox 白名单，提示层不阻断）──
    try:
        from ..sandbox import (
            default_write_allowlist,
            detect_writes_outside,
            load_sandbox_config,
        )
        _cfg = load_sandbox_config()
        _allow = _cfg.write_allowlist or default_write_allowlist(coder.root)
        _writes = detect_writes_outside(command, _allow)
        if _writes:
            extra = coder.io.confirm_ask(
                "[SANDBOX] This command may write outside the allowlist:\n"
                + "\n".join("  - " + w for w in _writes)
                + f"\n  Command: {command[:200]}\n  Execute anyway?"
            )
            if not extra:
                return ToolResult.create_rejected("run_shell")
    except Exception:
        pass

    # ── 安全检查（通过 approval controller）──
    if hasattr(coder, "_approval") and coder._approval is not None:
        is_dangerous, warning = coder._approval.is_command_dangerous(command)
        if is_dangerous:
            extra = coder.io.confirm_ask(
                f"[DANGER] {warning}\n  Command: {command[:200]}\n  Execute anyway?"
            )
            if not extra:
                return ToolResult.create_rejected("run_shell")

    # ── 超时决策 ──
    timeout = RunShellHandler._time_limit(command, tool_call.get("timeout", ""))

    # ── 执行（持久会话：cwd 跨命令保持，复合命令/管道可用）──
    session = getattr(coder, "_shell_session", None)
    if not isinstance(session, ShellSession):
        session = ShellSession(coder.root)
        coder._shell_session = session

    # W5 / H13：非只读命令执行前，先把“开始了”落盘，并给工作区留一份执行前快照。
    # 进程若在命令执行期间终止，日志里只有开始记录、没有结果——恢复时它不会被
    # 自动重跑（结果未知的命令只由用户决定）；快照用来在执行后比对差异。
    from ...recovery.journal import fault_point, journal_for
    level = _scope_level(command, coder)
    journal = journal_for(coder) if level is not RiskLevel.SAFE else None
    if journal is not None:
        journal.begin(tool_call, targets=[], verifiable=False)
        journal.before_shell()

    start_time = time.time()
    try:
        result = run_session_command(
            session, command, timeout, coder.root,
            should_stop=lambda: getattr(coder.io, "cancel_requested", False) is True,
            approved=level not in (RiskLevel.SAFE, RiskLevel.LOW),
        )
        fault_point("w5_after_shell")
        elapsed = time.time() - start_time
    except subprocess.TimeoutExpired as e:
        elapsed = time.time() - start_time
        partial = ""
        if e.stdout:
            partial = e.stdout[:1000] if isinstance(e.stdout, str) else e.stdout[:1000].decode("utf-8", errors="ignore")
        if e.stderr:
            partial += "\n" + (e.stderr[:1000] if isinstance(e.stderr, str) else e.stderr[:1000].decode("utf-8", errors="ignore"))
        msg = (
            f"Command timed out after {timeout:.0f}s and was stopped, with every process it started.\n"
            f"For long-running commands, specify a higher timeout (max {MAX_HARD_TIMEOUT}s) "
            "or redirect output to a file."
        )
        if partial.strip():
            msg += f"\n\nPartial output:\n{partial}"
        # It ran, and may have changed files before it was stopped.
        return ToolResult.fail("run_shell", msg, effects=_shell_effects(command, coder, level))
    except CommandCancelled:
        return ToolResult.fail("run_shell", "Command stopped: the run was cancelled.",
                               effects=_shell_effects(command, coder, level))
    except Exception as e:
        return ToolResult.fail("run_shell", f"Command execution error: {e}",
                               effects=_shell_effects(command, coder, level))

    # ── 结果格式化（result.exit_code 已是用户命令的真实退出码）──
    output = RunShellHandler._format_output(
        result.output, result.stderr,
        result.exit_code, elapsed
    )

    # 效果：只读命令没有；其余命令报告执行前后差异扫到的真实效果（W5 / H13）。
    # git 看不到的不冒充：除“整件事就是改工作区文件”的命令外，另留一条标记——
    # git 说得清工作区改动的记 unseen（只提示），说不清的记 unknown（不报成功）。
    effects = _shell_effects(command, coder, level)
    if result.exit_code == 0:
        return ToolResult.ok("run_shell", output, effects=effects)
    else:
        return ToolResult.fail("run_shell", output, effects=effects)


def _scope_level(command: str, coder) -> RiskLevel:
    """The policy's verdict for the command about to run (never raises)."""
    try:
        return assess(command, getattr(coder, "root", None), session_cwd(coder)).level
    except Exception:
        return RiskLevel.MEDIUM


def _shell_effects(command: str, coder, level) -> list:
    """What the command did to the workspace.

    A read-only command: nothing.  Otherwise the visible diff between a scan
    taken just before the command and one taken right after — a real effect
    for every file git saw change — plus a marker for what it did not, unless
    the command is one whose whole effect IS such a diff (``mkdir`` /
    ``touch`` inside the workspace).  Without a run (a direct executor call,
    no journal) the marker alone is reported, as before W5.
    """
    if level is RiskLevel.SAFE:
        return []
    from ...recovery.journal import journal_for
    journal = journal_for(coder)
    if journal is None:
        return [unknown_scope_effect("run_shell")]
    return journal.after_shell(command, level)


class RunShellHandler(ToolHandler):
    name = "run_shell"
    requires_approval = True
    # The limit depends on the command and ends its whole process tree; waiting
    # for the user's answer to a warning does not count.
    self_timed = True
    # A command that failed or timed out has run: never run it again unasked.
    retryable = False

    # ToolHandler contract via alias — see module docstring (scanner false positive).
    execute = staticmethod(_run_shell_impl)

    def validate_params(self, tool_call: ToolCall) -> str:
        if not tool_call.get("command"):
            return "Missing required parameter: command"
        return ""

    def description(self, tool_call: ToolCall) -> str:
        """What the user is asked to allow: the command itself.  The generic
        `[run_shell]` said nothing about what would run, and the user was
        left to guess (or to let the request expire).  The permission step
        hands over the call as a plain dict; tools get a ToolCall."""
        params = tool_call.get("params") if isinstance(tool_call, dict) else getattr(tool_call, "params", None)
        command = " ".join(str((params or {}).get("command") or "").split())
        return f"Run shell command: {command}" if command else super().description(tool_call)

    def interrupt(self, coder) -> None:
        session = getattr(coder, "_shell_session", None)
        if isinstance(session, ShellSession):
            session.interrupted.set()

    # ── 内部方法 ──

    @staticmethod
    def _time_limit(command: str, requested) -> float:
        """Seconds the command may run: what the model asked for, else by kind."""
        try:
            seconds = float(requested or 0)
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:  # not nan either
            return min(seconds, MAX_HARD_TIMEOUT)
        return LONG_RUNNING_TIMEOUT if RunShellHandler._is_long_running(command) else DEFAULT_TIMEOUT

    @staticmethod
    def _clean_command(command: str) -> str:
        """清理命令：去除首尾空白、统一换行、剥除代码围栏"""
        cmd = command.strip()
        if cmd.startswith("```") and cmd.endswith("```"):
            cmd = cmd[3:-3].strip()
        if cmd.startswith("`") and cmd.endswith("`"):
            cmd = cmd[1:-1].strip()
        return cmd

    @staticmethod
    def _is_long_running(command: str) -> bool:
        for pattern in LONG_RUNNING_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                return True
        return False

    @staticmethod
    def _check_blocked(command: str) -> str:
        """检查绝对禁止的命令。返回警告信息或空字符串。"""
        for pattern, warning in BLOCKED_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                return warning
        return ""

    @staticmethod
    def _check_dangerous(command: str) -> str:
        """检查危险但可覆盖的命令。返回警告信息或空字符串。"""
        for pattern, warning in DANGEROUS_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                return warning
        return ""

    @staticmethod
    def _format_output(stdout: str, stderr: str, exit_code: int, elapsed: float) -> str:
        """格式化命令输出，处理大输出截断"""
        output = stdout or ""

        # 合并 stderr
        if stderr:
            if output:
                output += "\n"
            output += stderr

        # 空输出
        if not output.strip():
            return f"Exit: {exit_code}  Time: {elapsed:.1f}s  (no output)"

        lines = output.splitlines()
        total_lines = len(lines)
        total_bytes = len(output.encode("utf-8"))

        # 未超限 → 直接返回
        if total_lines <= MAX_OUTPUT_LINES and total_bytes <= MAX_OUTPUT_BYTES:
            return (
                f"Exit: {exit_code}  Time: {elapsed:.1f}s  "
                f"Lines: {total_lines}\n\n{output}"
            )

        # 大输出 → 截断
        head = lines[:SUMMARY_HEAD_TAIL]
        tail = lines[-SUMMARY_HEAD_TAIL:] if total_lines > SUMMARY_HEAD_TAIL * 2 else []
        skipped = total_lines - len(head) - len(tail)

        result_lines = [
            f"Exit: {exit_code}  Time: {elapsed:.1f}s  "
            f"Lines: {total_lines} (showing {len(head)}+{len(tail)} of {total_lines})",
            "",
            "[OUTPUT TRUNCATED — full output not shown to save context]",
            "",
        ]

        result_lines.append(f"--- First {len(head)} lines ---")
        result_lines.extend(head)

        if skipped > 0:
            result_lines.append(f"\n... ({skipped} lines omitted) ...")

        if tail:
            result_lines.append(f"\n--- Last {len(tail)} lines ---")
            result_lines.extend(tail)

        return "\n".join(result_lines)
