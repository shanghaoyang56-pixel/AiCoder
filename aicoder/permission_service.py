"""Unified permission service — the single decision point for tool calls.

Both execution paths (the LangGraph ``permission_node`` and the legacy
``ToolExecutor``) evaluate every tool request through :func:`evaluate`.
Four policy layers, applied in order:

  ModePolicy       the mode ceiling — sniff/plan are read-only, act is full
  SecurityPolicy   absolute blocks (destructive shell, path escape)
  ApprovalPolicy   user tier settings (yolo / categories / allowlist / blocklist)
  WorkspacePolicy  file paths must resolve inside the workspace

Mode only decides the CEILING: yolo or per-category auto-approval can never
lift a read-only mode into editing, and no tier can un-block a CRITICAL
command. The model never participates in this decision — it only proposes
tool calls.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .modes.config import FILE_EDIT_TOOLS, get_mode_config
from .shell_policy import RiskLevel, assess, assess_argv

if TYPE_CHECKING:
    from .approval import ApprovalController


@dataclass(frozen=True)
class PermissionDecision:
    """Unified verdict consumed by every execution path."""

    allowed: bool
    requires_confirmation: bool
    reason: str = ""
    risk_level: RiskLevel = RiskLevel.MEDIUM

    @property
    def behavior(self) -> str:
        """Legacy 3-value mapping (allow / ask / deny) for older call sites."""
        if self.allowed:
            return "allow"
        if self.requires_confirmation:
            return "ask"
        return "deny"


def evaluate(
    mode: str,
    tool_name: str,
    params: dict[str, Any] | None,
    approval: ApprovalController | None = None,
    root: str | None = None,
    cwd: str | None = None,
) -> PermissionDecision:
    """Evaluate one tool request against every policy layer.

    Args:
        mode: current mode (sniff / plan / act; unknown modes resolve to act).
        tool_name: requested tool.
        params: tool arguments (``command`` for run_shell, ``path`` for files).
        approval: the user's ApprovalController (tier settings), if loaded.
        root: workspace root, enables workspace path verification.
        cwd: directory a run_shell command will run in (default: the root).

    Returns:
        A :class:`PermissionDecision` — never raises on bad input.
    """
    params = params or {}
    cfg = get_mode_config(mode)
    path = params.get("path") or params.get("file_path") or ""

    # Defensive: mock coders may carry non-str roots; fall back to CWD.
    ws_root = root if isinstance(root, str) and root else os.getcwd()

    # ---- WorkspacePolicy: file tools must resolve inside the workspace ----
    # (workspace is imported lazily: importing it at module scope pulls
    # aicoder.tools' __init__ → executor → back here, a cycle.)
    if path and (tool_name in FILE_EDIT_TOOLS or tool_name == "read_file"):
        from .security.workspace import (
            PathEscapeError,
            ProtectedPathError,
            resolve_workspace_path,
            resolve_workspace_write_path,
        )

        try:
            if tool_name in FILE_EDIT_TOOLS:
                resolve_workspace_write_path(ws_root, path)
            else:
                resolve_workspace_path(ws_root, path)
        except PathEscapeError as exc:
            return PermissionDecision(False, False, str(exc), RiskLevel.HIGH)
        except ProtectedPathError as exc:
            return PermissionDecision(False, False, str(exc), RiskLevel.HIGH)

    # ---- ModePolicy: read-only modes cap everything below ----
    if not cfg.editable:
        if tool_name in FILE_EDIT_TOOLS:
            return PermissionDecision(
                False, False,
                f"{cfg.label} MODE is read-only. Use read_file, search_files, "
                "list_files, list_code_defs, run_shell (read-only), or switch "
                "to /act to implement changes.",
                RiskLevel.HIGH,
            )
        if tool_name == "run_shell":
            verdict = assess(params.get("command", ""), ws_root, cwd)
            if verdict.blocked:
                return PermissionDecision(
                    False, False, f"[SECURITY] {verdict.reasons[0]}", RiskLevel.CRITICAL
                )
            if verdict.level is RiskLevel.SAFE:
                return PermissionDecision(
                    True, False,
                    f"{cfg.label} mode allows inspection shell commands",
                    RiskLevel.SAFE,
                )
            return PermissionDecision(
                False, False,
                f"{cfg.label} MODE only allows read-only shell inspection commands. "
                "Switch to /act before running mutating shell commands.",
                verdict.level,
            )
        if tool_name in cfg.visible_tools:
            return PermissionDecision(
                True, False, "read-only mode allows exploration tools", RiskLevel.SAFE
            )
        return PermissionDecision(
            False, False,
            f"{cfg.label} MODE does not expose tool '{tool_name}'",
            RiskLevel.MEDIUM,
        )

    # ---- act mode ----
    if tool_name == "run_shell":
        command = (params.get("command") or "").strip()
        verdict = assess(command, ws_root, cwd)
        if verdict.blocked:
            return PermissionDecision(
                False, False, f"[SECURITY] {verdict.reasons[0]}", RiskLevel.CRITICAL
            )
        if verdict.level in (RiskLevel.SAFE, RiskLevel.LOW):
            return PermissionDecision(
                True, False,
                "act mode auto-approves routine shell commands",
                verdict.level,
            )
        # ApprovalPolicy tiers: yolo / execute_all_cmds / explicit allowlist.
        # A HIGH (dangerous) verdict still routes through the controller so
        # block_dangerous_cmds and yolo keep their documented semantics.
        if approval is not None:
            ok, reason = approval.should_auto_approve(tool_name, params, root=root, cwd=cwd)
            if ok:
                return PermissionDecision(True, False, reason, verdict.level)
            return PermissionDecision(False, True, reason or "requires approval", verdict.level)
        return PermissionDecision(False, True, "requires approval", verdict.level)

    if tool_name in FILE_EDIT_TOOLS:
        # ApprovalPolicy: blocklist vetoes outright, then tier auto-approve.
        if approval is not None and approval.is_path_blocked(path):
            return PermissionDecision(False, False, f"path in blocklist: {path}", RiskLevel.HIGH)
        if approval is not None:
            ok, reason = approval.should_auto_approve(tool_name, params)
            if ok:
                return PermissionDecision(True, False, reason, RiskLevel.MEDIUM)
        return PermissionDecision(False, True, "requires approval (edit_files)", RiskLevel.MEDIUM)

    if tool_name in cfg.visible_tools:
        # Read-only / navigation / plan tools in act mode: allow. (Fixes the
        # old behavior where read_file in act fell through to "ask".)
        return PermissionDecision(True, False, "read-only tool", RiskLevel.SAFE)

    # Unknown tools and MCP tools: conservative confirmation.
    return PermissionDecision(False, True, "", RiskLevel.MEDIUM)


def _looks_like_path(arg: str) -> bool:
    return bool(arg) and (
        os.path.isabs(arg) or "/" in arg or "\\" in arg or bool(os.path.splitext(arg)[1])
    )


def _outside_workspace(root: str, cwd: str | None, argv: list[str]) -> str | None:
    """The first execution directory / path argument that escapes *root*."""
    from .security.workspace import WorkspaceEscapeError, is_inside_workspace, resolve_workspace_path

    if cwd:
        try:
            resolve_workspace_path(root, cwd)
        except WorkspaceEscapeError:
            return cwd
    # A relative path argument belongs to the directory the command runs in.
    base = cwd or root
    for arg in argv[1:]:
        if not arg.startswith("-") and _looks_like_path(arg) and not is_inside_workspace(root, arg, base):
            return arg
    return None


def evaluate_command(
    mode: str,
    argv: list[str] | None,
    cwd: str | None = None,
    approval: ApprovalController | None = None,
    root: str | None = None,
) -> PermissionDecision:
    """Authorize a runtime-planned command that runs WITHOUT a shell.

    Used by the verification runner.  It gets no privilege the agent itself
    would not have — the same policy layers as a ``run_shell`` request:

      SecurityPolicy   shell_policy.assess_argv absolute blocks first
      WorkspacePolicy  cwd and every path argument must resolve inside root
      ModePolicy       read-only modes allow SAFE inspection commands only
      ApprovalPolicy   the user's tiers decide; a command that would need a
                       confirmation prompt is NOT authorized, because the
                       verifier never prompts — it records the reason instead.

    No controller loaded means the documented default tiers.
    """
    argv = [a for a in (argv or []) if isinstance(a, str)]
    cfg = get_mode_config(mode)
    ws_root = root if isinstance(root, str) and root else os.getcwd()

    # ---- SecurityPolicy: absolute blocks override everything ----
    verdict = assess_argv(argv, ws_root, cwd)
    if verdict.blocked:
        return PermissionDecision(
            False, False, f"[SECURITY] {verdict.reasons[0]}", RiskLevel.CRITICAL,
        )

    # ---- WorkspacePolicy ----
    outside = _outside_workspace(ws_root, cwd, argv)
    if outside:
        return PermissionDecision(
            False, False, f"{outside} resolves outside workspace {ws_root}", RiskLevel.HIGH,
        )

    # ---- ModePolicy: read-only modes cap everything below SAFE ----
    if not cfg.editable and verdict.level is not RiskLevel.SAFE:
        return PermissionDecision(
            False, False,
            f"{cfg.label} MODE only allows read-only commands",
            verdict.level,
        )

    # ---- ApprovalPolicy ----
    from .approval import ApprovalController

    controller = approval if isinstance(approval, ApprovalController) else ApprovalController()
    allowed, reason = controller.auto_approve_assessed(verdict)
    if allowed:
        return PermissionDecision(True, False, reason, verdict.level)
    return PermissionDecision(False, True, reason, verdict.level)
