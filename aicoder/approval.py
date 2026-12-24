"""
Auto-approval system — 3-tier permission model.

Modeled after Cline's AutoApprovalSettings + CommandPermissionController.

Tier 1: Global bypass
  - yolo mode          → approve everything
  - auto_approve_all   → approve everything

Tier 2: Per-category settings
  - read_files          → auto-approve file reads
  - edit_files          → auto-approve file edits
  - execute_safe_cmds   → auto-approve known-safe commands
  - execute_all_cmds    → auto-approve ALL commands
  - list_files          → auto-approve directory listings
  - search_files        → auto-approve regex searches
  - list_code_defs      → auto-approve code definition extraction

Tier 3: Extra guards
  - block_dangerous_cmds → always ask for dangerous commands
  - command_allowlist    → explicit list of allowed commands
  - blocklist            → explicit list of blocked paths/patterns
"""
from __future__ import annotations

import os
import re
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from .shell_policy import (
    DANGEROUS_PATTERNS,
    CommandAssessment,
    RiskLevel,
    assess,
    is_simple_command,
)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@dataclass
class AutoApprovalSettings:
    """Per-category auto-approval flags."""

    # Global
    yolo: bool = False
    auto_approve_all: bool = False

    # Per tool category
    read_files: bool = False
    edit_files: bool = False
    execute_safe_cmds: bool = True    # safe commands auto-approved by default
    execute_all_cmds: bool = False
    list_files: bool = True            # low-risk, auto-approved by default
    search_files: bool = True
    list_code_defs: bool = True

    # Extra guards
    block_dangerous_cmds: bool = True
    command_allowlist: list[str] = field(default_factory=list)
    blocklist: list[str] = field(default_factory=list)  # blocked paths/patterns

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict | None) -> "AutoApprovalSettings":
        if not d:
            return cls()
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in valid})


# ---------------------------------------------------------------------------
# Tool → category mapping
# ---------------------------------------------------------------------------

TOOL_CATEGORY_MAP: dict[str, str] = {
    "read_file": "read_files",
    "write_file": "edit_files",
    "edit_file": "edit_files",
    "run_shell": "execute_safe_cmds",  # handled separately
    "list_files": "list_files",
    "search_files": "search_files",
    "list_code_defs": "list_code_defs",
}

# Tools that should always show a diff/confirmation even when auto-approved
ALWAYS_SHOW_RESULT = {"write_file", "edit_file", "run_shell"}


# ---------------------------------------------------------------------------
# Command safety classification
# ---------------------------------------------------------------------------
# NOTE: command classification is owned by aicoder.shell_policy.assess() —
# the single structured entry point. This module only holds the user's
# tier SETTINGS and the allowlist/blocklist on top of it.


# ---------------------------------------------------------------------------
# Permission controller
# ---------------------------------------------------------------------------

class ApprovalController:
    """Central permission decision engine."""

    def __init__(self, settings: AutoApprovalSettings | None = None):
        self.settings = settings or AutoApprovalSettings()

    def format_approval_title(self, tool_name: str, description: str) -> str:
        return description

    # ---- public API --------------------------------------------------------

    def should_auto_approve(
        self,
        tool_name: str,
        params: dict | None = None,
        root: str | None = None,
        cwd: str | None = None,
    ) -> tuple[bool, str]:
        """Return (auto_approve: bool, reason: str)."""
        params = params or {}

        # Tier 1: global bypass
        if self.settings.yolo or self.settings.auto_approve_all:
            return True, "global bypass (yolo / auto-approve-all)"

        # Tier 2: per-category
        category = TOOL_CATEGORY_MAP.get(tool_name)
        if category is None:
            return False, f"unknown tool category: {tool_name}"

        # run_shell has special handling
        if tool_name == "run_shell":
            return self._check_command(params.get("command", ""), root, cwd)

        # Other tools: check the category flag
        if getattr(self.settings, category, False):
            return True, f"auto-approved: {category}"

        # Tier 3: blocklist check for file tools
        if tool_name in ("write_file", "edit_file"):
            path = params.get("path", "") or params.get("file_path", "")
            if self.is_path_blocked(path):
                return False, f"path in blocklist: {path}"

        return False, f"requires approval ({category})"

    def is_command_safe(self, command: str, root: str | None = None, cwd: str | None = None) -> bool:
        """Check if a shell command is auto-safe.

        Delegates to ``shell_policy.assess`` — a command qualifies only as a
        single simple command on the conservative allowlist (no operators,
        no redirects, no substitution, no multi-command).
        """
        return assess(command, root, cwd).level.value == "safe"

    def is_command_dangerous(self, command: str) -> tuple[bool, str]:
        """Check if a shell command matches known-dangerous patterns."""
        for pattern, warning in DANGEROUS_PATTERNS:
            if re.search(pattern, command, re.IGNORECASE):
                return True, warning
        return False, ""

    def command_in_allowlist(self, command: str) -> bool:
        """Check if a command matches any entry in the explicit allowlist.

        Compound/redirecting commands never match — an allowlist entry
        authorizes ONE simple command, not everything prefixed with it
        (`ls` in the allowlist must not authorize `ls && rm`).
        """
        command = (command or "").strip()
        if not self.settings.command_allowlist or not command:
            return False
        if not is_simple_command(command):
            return False
        for allowed in self.settings.command_allowlist:
            allowed = (allowed or "").strip()
            if not allowed:
                continue
            if command == allowed or command.startswith(allowed + " "):
                return True
        return False

    # ---- internals ---------------------------------------------------------

    def _check_command(self, command: str, root: str | None = None, cwd: str | None = None) -> tuple[bool, str]:
        """Full command approval check."""
        # Always allow safe commands when execute_safe_cmds is on
        if self.settings.execute_safe_cmds and self.is_command_safe(command, root, cwd):
            return True, "safe command auto-approved"

        # Always allow commands in the explicit allowlist
        if self.command_in_allowlist(command):
            return True, "command in allowlist"

        # Always approve when execute_all_cmds is on and command is not dangerous
        if self.settings.execute_all_cmds:
            is_dangerous, warning = self.is_command_dangerous(command)
            if not is_dangerous:
                return True, "all commands auto-approved"
            if self.settings.block_dangerous_cmds:
                return False, warning
            return True, "dangerous command allowed (block_dangerous_cmds disabled)"

        # Block dangerous commands
        if self.settings.block_dangerous_cmds:
            is_dangerous, warning = self.is_command_dangerous(command)
            if is_dangerous:
                return False, warning

        return False, "requires approval"

    def auto_approve_assessed(self, verdict: CommandAssessment) -> tuple[bool, str]:
        """Tier decision for a command already classified by ``shell_policy``.

        Used for runtime-planned commands that never prompt (verification):
        the answer is final — ``True`` means auto-approved by the user's
        tiers, ``False`` means it would need the user's confirmation.
        """
        settings = self.settings
        if verdict.blocked:
            return False, verdict.reasons[0] if verdict.reasons else "blocked command"
        if settings.yolo or settings.auto_approve_all:
            return True, "global bypass (yolo / auto-approve-all)"
        if verdict.level is RiskLevel.SAFE and settings.execute_safe_cmds:
            return True, "safe command auto-approved"
        if settings.execute_all_cmds:
            if verdict.level is RiskLevel.HIGH and settings.block_dangerous_cmds:
                return False, verdict.reasons[0] if verdict.reasons else "dangerous command"
            return True, "all commands auto-approved"
        return False, f"requires approval ({verdict.level.value} risk)"

    def is_path_blocked(self, path: str) -> bool:
        """True when ``path`` matches the user's blocklist (public veto check)."""
        if not self.settings.blocklist or not path:
            return False
        for pattern in self.settings.blocklist:
            try:
                if re.search(pattern, path):
                    return True
            except re.error:
                if pattern in path:
                    return True
        return False

    # Backwards-compatible alias
    _is_blocked = is_path_blocked


# ---------------------------------------------------------------------------
# Config persistence
# ---------------------------------------------------------------------------

def _config_path() -> Path:
    return Path.home() / ".aicoder" / "approval_settings.json"


def load_approval_settings() -> AutoApprovalSettings:
    path = _config_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return AutoApprovalSettings.from_dict(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return AutoApprovalSettings()


def save_approval_settings(settings: AutoApprovalSettings) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings.to_dict(), f, ensure_ascii=False, indent=2)
