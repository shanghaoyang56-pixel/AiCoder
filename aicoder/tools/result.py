"""工具调用、结果与执行状态数据类"""
import difflib
import hashlib
import os
from dataclasses import dataclass, field


@dataclass
class ToolCall:
    name: str = ""
    params: dict[str, str] = field(default_factory=dict)
    # Unified call id: FC runners carry the provider's tool_call id, CoT
    # carries its tc_N id. Propagates to RPC notifications (trace joins
    # model_call -> tool_call -> UI events across layers).
    id: str = ""
    # W5 / H14: how the call was authorized — "policy" (a tier allowed it),
    # "user" (confirmed in this process), "recorded" (the journal holds an
    # approval from before an interruption), "" outside a run.  The operation
    # journal writes it with the start of the operation.
    approval: str = ""
    def get(self, key: str, default: str = "") -> str:
        return self.params.get(key, default)


@dataclass
class TextBlock:
    content: str


# ---------------------------------------------------------------------------
# File effects — what a tool call actually changed
# ---------------------------------------------------------------------------

# FileEffect.action values:
#   created / modified  a real change to the workspace (a valid change)
#   unchanged           the write landed byte-identical content — NOT a change
#   unknown             the tool may have changed files but the scope is not
#                       known (a shell command git cannot account for)
#   unseen              a shell command ran and git showed every change it
#                       made to the workspace; what git cannot see (ignored
#                       files, anything outside the workspace) was not checked
FILE_EFFECT_ACTIONS = ("created", "modified", "unchanged", "unknown", "unseen")


def digest_bytes(data: bytes) -> str:
    """sha256 hex digest — the identity of one file version."""
    return hashlib.sha256(data).hexdigest()


def file_digest(path: str) -> str | None:
    """Digest of the bytes actually on disk, or None when missing/unreadable."""
    try:
        with open(path, "rb") as fh:
            return digest_bytes(fh.read())
    except OSError:
        return None


def relative_path(path: str, root: str) -> str:
    """Workspace-relative posix form of *path*.

    Every effect, observation and ledger entry spells a path the same way,
    whatever the model wrote (``./a/b.py``, ``a\\b.py``, an absolute path).
    Falls back to the absolute posix form when *path* is not under *root*.
    """
    rel = None
    try:
        rel = os.path.relpath(path, root)
    except (TypeError, ValueError):  # unusable root, or another drive on Windows
        pass
    if not rel or rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return str(path).replace("\\", "/")
    return rel.replace("\\", "/")


@dataclass
class FileEffect:
    """What one tool call did to one workspace path (single-step effect).

    The handler that performed the write reports it; ``graph/nodes.py`` is
    the single place that merges effects into the run-level TouchedFiles.
    """
    action: str
    path: str = ""          # workspace-relative posix path
    before: str = ""        # digest before the write ("" = did not exist)
    after: str = ""         # digest after the write
    tool: str = ""

    @property
    def is_change(self) -> bool:
        return self.action in ("created", "modified")

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "path": self.path,
            "before": self.before,
            "after": self.after,
            "tool": self.tool,
        }

    @classmethod
    def from_dict(cls, data) -> "FileEffect":
        if isinstance(data, FileEffect):
            return data
        d = data if isinstance(data, dict) else {}
        return cls(
            action=str(d.get("action", "")),
            path=str(d.get("path", "")),
            before=str(d.get("before", "")),
            after=str(d.get("after", "")),
            tool=str(d.get("tool", "")),
        )


def write_effect(
    tool: str,
    full_path: str,
    root: str,
    before: str | None,
    after: str | None,
) -> FileEffect:
    """Classify one completed write by comparing what was and is on disk.

    ``before is None`` means the path did not exist.  Raises OSError when the
    written file cannot be read back — a write whose content cannot be
    confirmed must not be reported as a change.
    """
    if after is None:
        raise OSError(f"cannot read back written file: {full_path}")
    if before is None:
        action = "created"
    elif before == after:
        action = "unchanged"
    else:
        action = "modified"
    return FileEffect(
        action=action, path=relative_path(full_path, root),
        before=before or "", after=after, tool=tool,
    )


def unknown_scope_effect(tool: str) -> FileEffect:
    """Marker for a tool that may have changed files with an unknown scope."""
    return FileEffect(action="unknown", tool=tool)


def unseen_scope_effect(tool: str) -> FileEffect:
    """Marker next to the visible effects of a command: what git cannot see
    of it was not checked.  Reported to the reader, no obstacle to success."""
    return FileEffect(action="unseen", tool=tool)


@dataclass
class ToolResult:
    tool_name: str
    success: bool
    output: str = ""
    error: str = ""
    rejected: bool = False
    meta: dict = field(default_factory=dict)
    # Structured single-step effects on the workspace (empty for read-only
    # tools, failures and rejections).  ``meta.files`` stays what it was: the
    # paths a tool looked up or returned, for retrieval and older consumers.
    effects: list[FileEffect] = field(default_factory=list)

    @classmethod
    def ok(
        cls,
        tool_name: str,
        output: str,
        meta: dict | None = None,
        effects: list[FileEffect] | None = None,
    ) -> "ToolResult":
        m = dict(meta or {})
        m.setdefault("success", True)
        m.setdefault("rejected", False)
        m.setdefault("tool_name", tool_name)
        m.setdefault("summary", f"Tool '{tool_name}' succeeded.")
        m.setdefault("files", [])
        m.setdefault("recommended_next", "")
        m.setdefault("error_type", "")
        return cls(
            tool_name=tool_name, success=True, output=output, meta=m,
            effects=list(effects or []),
        )

    @classmethod
    def fail(
        cls,
        tool_name: str,
        error: str,
        meta: dict | None = None,
        effects: list[FileEffect] | None = None,
    ) -> "ToolResult":
        m = dict(meta or {})
        m.setdefault("success", False)
        m.setdefault("rejected", False)
        m.setdefault("tool_name", tool_name)
        m.setdefault("error_type", "execution_error")
        m.setdefault("summary", f"Tool '{tool_name}' failed: {error}")
        m.setdefault("files", [])
        m.setdefault("recommended_next", "Check parameters, try a different tool, or retry.")
        return cls(
            tool_name=tool_name, success=False, error=error, output=error, meta=m,
            effects=list(effects or []),
        )

    @classmethod
    def create_rejected(cls, tool_name: str) -> "ToolResult":
        return cls(
            tool_name=tool_name,
            success=False,
            rejected=True,
            error="User rejected the tool call.",
            meta={
                "success": False,
                "rejected": True,
                "tool_name": tool_name,
                "error_type": "user_rejected",
                "summary": f"Tool '{tool_name}' rejected by user.",
                "files": [],
                "recommended_next": "Try an alternative approach.",
            },
        )

    @classmethod
    def blocked(cls, tool_name: str, reason: str) -> "ToolResult":
        return cls(
            tool_name=tool_name,
            success=False,
            error=reason,
            meta={
                "success": False,
                "rejected": False,
                "tool_name": tool_name,
                "error_type": "blocked",
                "summary": f"Tool '{tool_name}' blocked: {reason}",
                "files": [],
                "recommended_next": "Resolve the blocking issue or try a different tool.",
            },
        )

    def to_message(self) -> dict:
        label = "[" + self.tool_name + "]"
        if self.rejected:
            return {"role": "user", "content": label + " REJECTED by user."}
        if self.success:
            if self.output.strip():
                t = label + " Result:\n" + self.output
            else:
                t = label + " OK (no output)."
            return {"role": "user", "content": t}
        return {"role": "user", "content": label + " FAILED:\n" + self.error}


def build_unified_diff(old_text: str, new_text: str, path: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=path,
            tofile=path,
            lineterm="",
        )
    )


@dataclass
class ExecutionState:
    consecutive_mistake_count: int = 0
    last_tool_name: str = ""
    last_tool_params: dict = field(default_factory=dict)
    repeated_call_count: int = 0
    did_reject_tool: bool = False
    had_file_edits: bool = False
    max_repeated_calls: int = 3
    max_consecutive_mistakes: int = 5
    mode: str = "act"

    def reset(self):
        """Start a fresh run: forget edits, rejections and repeat counts."""
        self.consecutive_mistake_count = 0
        self.last_tool_name = ""
        self.last_tool_params = {}
        self.repeated_call_count = 0
        self.did_reject_tool = False
        self.had_file_edits = False

    def begin_step(self):
        """Called before each model call (W2 / H04) — NOT a reset.

        Only single-step bookkeeping belongs here.  The run-scoped facts
        survive the step boundary on purpose: a model that repeats the same
        failing call across steps is looping, the run does not forget that
        the user rejected a tool, and an edit made two steps ago still
        counts as an edit of this run.  (Resetting here used to wipe
        ``had_file_edits``, which silently disabled auto-commit.)
        """
        # No field of ExecutionState is single-step today.  Per-step data
        # (pending calls, observations) lives in graph state and is cleared
        # by the step's own nodes.

    def on_success(self, tool_name: str, params: dict):
        self.consecutive_mistake_count = 0
        self._update_last(tool_name, params)

    def on_failure(self, tool_name: str, params: dict):
        self.consecutive_mistake_count += 1
        self._update_last(tool_name, params)

    def _update_last(self, tool_name: str, params: dict):
        if tool_name == self.last_tool_name and params == self.last_tool_params:
            self.repeated_call_count += 1
        else:
            self.repeated_call_count = 0
        self.last_tool_name = tool_name
        self.last_tool_params = dict(params)

    @property
    def is_looping(self) -> bool:
        return self.repeated_call_count >= self.max_repeated_calls

    @property
    def too_many_errors(self) -> bool:
        return self.consecutive_mistake_count >= self.max_consecutive_mistakes

    @property
    def should_require_approval(self) -> bool:
        return self.consecutive_mistake_count >= 3

    @property
    def is_plan_mode(self) -> bool:
        return self.mode in ("plan", "sniff")
