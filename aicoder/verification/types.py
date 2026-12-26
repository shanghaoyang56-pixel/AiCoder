"""Verification types — structured models for post-action checks.

Every verification round produces a list of VerificationResult objects.
These are consumed by:
  - graph nodes (to decide recovery)
  - event store (for persistence and replay)
  - debug / trace / dump (for observability)

W1 / H03 contract:

* A task carries an ``argv`` + ``cwd`` and is executed WITHOUT a shell.
* A task carries ``files`` — the workspace-relative paths and the sha256 of
  the exact versions it is about to check — and its result repeats them, so
  evidence is bound to a file version and never inherited by another one.
* A result records *why* it did not run (``reason``), and a check that did
  not run is never a pass — not for a rejected command, a missing
  interpreter, or a timeout.

W3 / H07-H09 additions:

* A task runs in the PROJECT that owns the changed files (``cwd`` is the
  project directory) and says which toolchain it needs (``tool``, ``needs``),
  so the runner can tell "Maven is not installed" from "the code is wrong".
* A failed result carries structured ``failures`` — which test, where, what
  message — instead of only the head of the output, plus a ``signature`` to
  recognise the very same failure again, and the tests that were ``preexisting``
  (already failing before the run).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

VerificationStatus = Literal["passed", "failed", "skipped", "error"]
VerificationLevel = Literal["light", "standard", "strict"]

# VerificationResult.reason — stable codes for "this check did not run".
#   not_authorized        the permission decision did not allow the command
#   interpreter_missing   argv[0] does not exist, nor does a runtime the tool
#                         needs (the JDK for Maven)
#   tool_missing          a ``python -m <module>`` module is not installed, a
#                         file the tool needs is absent, the tool is not found
#   cwd_missing           the execution directory does not exist
#   timeout               the command exceeded its timeout
#   execution_error       the process could not be started / crashed oddly
#   empty_command         the task had neither argv nor a command
#   dependency_unresolved the build could not resolve its dependencies — the
#                         run failed, but not because of the code
NOT_RUN_REASONS = (
    "not_authorized",
    "interpreter_missing",
    "tool_missing",
    "cwd_missing",
    "timeout",
    "execution_error",
    "empty_command",
    "dependency_unresolved",
    "environment_error",
)

# VerificationResult.failure_kind — what a failed check ran into.
FAILURE_KINDS = ("tests", "build", "syntax", "types", "lint")


def _quote(token: str) -> str:
    if token and not any(ch in token for ch in ' \t"'):
        return token
    return '"' + token.replace('"', '\\"') + '"'


@dataclass
class VerificationTask:
    """A single verification command to run after a tool execution.

    Typical tasks: lint check, type check, test subset, syntax check.

    ``argv`` is the executable form (no shell is ever involved); ``command``
    is only the human-readable / legacy template form.  When ``argv`` is
    empty the runner tokenizes ``command`` — still without a shell.
    """

    task_id: str
    name: str
    command: str = ""
    required: bool = True
    timeout_ms: int = 120_000
    level: VerificationLevel = "standard"
    argv: list[str] = field(default_factory=list)
    cwd: str = ""  # "" = workspace root
    # relative path -> sha256 of the version this check is about
    files: dict[str, str] = field(default_factory=dict)
    # W3: the toolchain the command needs ("" | "python" | "node" | "maven") —
    # what the runner preflights and how it reads the failures — and files,
    # relative to cwd, that must exist for the command to mean anything.
    tool: str = ""
    needs: tuple[str, ...] = ()
    project: str = ""  # workspace-relative project directory ("" = root)

    @property
    def display(self) -> str:
        """Quoted single-line form for events, UI and approval reasons."""
        return " ".join(_quote(t) for t in self.argv) if self.argv else self.command

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "name": self.name,
            "command": self.command,
            "display": self.display,
            "required": self.required,
            "timeout_ms": self.timeout_ms,
            "level": self.level,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "files": dict(self.files),
            "tool": self.tool,
            "needs": list(self.needs),
            "project": self.project,
        }


@dataclass
class VerificationResult:
    """Outcome of a single verification task.

    status semantics:
      passed  — command exited 0
      failed  — command exited non-zero
      skipped — the command was not run (see ``reason``)
      error   — runner-level failure (timeout, missing interpreter, ...)

    ``files`` repeats the file versions the result is about, so a consumer
    can tell whether it still applies to what is on disk.

    W3 / H09: a failed result says WHAT failed.  ``failures`` lists the
    failing tests (or compile errors, syntax errors, type errors) with a
    location and a message; ``preexisting`` names those among them that were
    already failing before the run, so ``new_failures`` are the ones the run
    is accountable for.  ``signature`` identifies "this very failure" across
    rounds, and ``log_path`` keeps the complete output outside the workspace.
    """

    task_id: str
    status: VerificationStatus
    exit_code: int | None = None
    duration_ms: int = 0
    output_preview: str = ""
    error_message: str = ""
    reason: str = ""
    required: bool = True
    files: dict[str, str] = field(default_factory=dict)
    argv: list[str] = field(default_factory=list)
    cwd: str = ""
    reused: bool = False
    failures: list[dict] = field(default_factory=list)
    failure_kind: str = ""
    preexisting: list[str] = field(default_factory=list)
    signature: str = ""
    log_path: str = ""
    project: str = ""  # workspace-relative project directory the check ran in ("" = root)

    @property
    def ok(self) -> bool:
        return self.status == "passed"

    @property
    def ran(self) -> bool:
        """True when a real process exited and we have its exit code."""
        return self.status in ("passed", "failed")

    @property
    def failing_tests(self) -> list[str]:
        return [f.get("test", "") for f in self.failures if f.get("kind") in ("failed", "error")]

    @property
    def new_failures(self) -> list[dict]:
        """Failures this run is accountable for: not already failing before it."""
        return [f for f in self.failures if f.get("test", "") not in self.preexisting]

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "output_preview": self.output_preview,
            "error_message": self.error_message,
            "reason": self.reason,
            "required": self.required,
            "files": dict(self.files),
            "argv": list(self.argv),
            "cwd": self.cwd,
            "reused": self.reused,
            "failures": [dict(f) for f in self.failures],
            "failure_kind": self.failure_kind,
            "preexisting": list(self.preexisting),
            "signature": self.signature,
            "log_path": self.log_path,
            "project": self.project,
        }

    @classmethod
    def from_dict(cls, data: dict) -> VerificationResult:
        return cls(
            task_id=data["task_id"],
            status=data["status"],
            exit_code=data.get("exit_code"),
            duration_ms=data.get("duration_ms", 0),
            output_preview=data.get("output_preview", ""),
            error_message=data.get("error_message", ""),
            reason=data.get("reason", ""),
            required=data.get("required", True),
            files=dict(data.get("files") or {}),
            argv=list(data.get("argv") or []),
            cwd=data.get("cwd", ""),
            reused=bool(data.get("reused", False)),
            failures=[dict(f) for f in data.get("failures") or []],
            failure_kind=data.get("failure_kind", ""),
            preexisting=list(data.get("preexisting") or []),
            signature=data.get("signature", ""),
            log_path=data.get("log_path", ""),
            project=data.get("project", ""),
        )

    @classmethod
    def not_run(cls, task: VerificationTask, reason: str, detail: str = "") -> VerificationResult:
        """A task that was not executed — never a pass, whatever the reason."""
        return cls(
            task_id=task.task_id,
            status="skipped" if reason == "not_authorized" else "error",
            reason=reason,
            error_message=detail or reason,
            required=task.required,
            files=dict(task.files),
            argv=list(task.argv),
            cwd=task.cwd,
        )


@dataclass
class VerificationRound:
    """Aggregated results from one verification pass (multiple tasks)."""
    results: list[VerificationResult] = field(default_factory=list)
    triggered_by: str = ""  # tool name or event that triggered this round

    @property
    def all_passed(self) -> bool:
        """True only if nothing failed, errored, or was skipped while required.

        A skipped *optional* task does not spoil the round; a required task
        that did not run is explicitly not a pass.
        """
        for r in self.results:
            if r.status == "skipped":
                if r.required:
                    return False
                continue
            if not r.ok:
                return False
        return True

    @property
    def executed(self) -> list[VerificationResult]:
        """Results that come from a real process exit."""
        return [r for r in self.results if r.ran]

    @property
    def not_run(self) -> list[VerificationResult]:
        return [r for r in self.results if r.status in ("skipped", "error")]

    @property
    def pass_count(self) -> int:
        return sum(1 for r in self.results if r.ok)

    @property
    def fail_count(self) -> int:
        return sum(1 for r in self.results if r.status == "failed")

    @property
    def error_count(self) -> int:
        return sum(1 for r in self.results if r.status == "error")

    @property
    def skip_count(self) -> int:
        return sum(1 for r in self.results if r.status == "skipped")

    def to_dict(self) -> dict:
        return {
            "results": [r.to_dict() for r in self.results],
            "triggered_by": self.triggered_by,
            "all_passed": self.all_passed,
        }
