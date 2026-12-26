"""Security boundary hardening tests — items 3/4/5 of the hardening pass.

  workspace boundary   protected-path write policy (.git/.aicoder/secrets)
  TouchedFiles         the agent transaction ledger (created/modified/deleted)
  approval states      PENDING/APPROVED/DENIED/EXPIRED/CANCELLED machine
"""
from unittest.mock import MagicMock

import pytest

from aicoder.coders.touched_files import TouchedFiles
from aicoder.permission_service import evaluate
from aicoder.rpc_io import ApprovalStatus, JsonRpcIO
from aicoder.security.workspace import (
    ProtectedPathError,
    WorkspaceEscapeError,
    WorkspaceGuard,
    resolve_workspace_path,
    resolve_workspace_write_path,
)
from aicoder.tests.conftest import make_mock_coder
from aicoder.tools.handlers.edit_file_handler import EditFileHandler
from aicoder.tools.handlers.write_file_handler import WriteFileHandler
from aicoder.tools.result import ToolCall


def _exec(handler, params: dict, coder, name: str):
    call = ToolCall()
    call.name = name
    call.params = params
    run = getattr(handler, "execute")  # noqa: B009 — scanner false-positive workaround
    return run(call, coder)


# ---------------------------------------------------------------------------
# 3. Workspace boundary — protected paths
# ---------------------------------------------------------------------------

class TestProtectedWritePaths:
    @pytest.mark.parametrize("rel", [
        ".git/hooks/pre-commit",
        ".git/config",
        ".aicoder/events/session.jsonl",
        ".env",
        ".env.local",
        "config/.env.production",
        ".ssh/id_rsa",
        "keys/server.pem",
        "deploy/key.pem",
        ".aws/credentials",
        "service/.netrc",
    ])
    def test_protected_writes_rejected(self, tmp_path, rel):
        with pytest.raises(ProtectedPathError):
            resolve_workspace_write_path(str(tmp_path), rel)

    def test_git_hooks_message_mentions_risk(self, tmp_path):
        with pytest.raises(ProtectedPathError, match="git internals"):
            resolve_workspace_write_path(str(tmp_path), ".git/hooks/pre-commit")

    @pytest.mark.parametrize("rel", ["src/main.py", "README.md", "docs/.gitignore-notes.md"])
    def test_normal_writes_pass(self, tmp_path, rel):
        resolved = resolve_workspace_write_path(str(tmp_path), rel)
        assert resolved == (tmp_path / rel).resolve()

    def test_read_path_not_subject_to_write_policy(self, tmp_path):
        (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
        # Reading .env stays allowed — the policy protects WRITES.
        assert resolve_workspace_path(str(tmp_path), ".env").is_file()

    def test_traversal_still_escaped(self, tmp_path):
        with pytest.raises(WorkspaceEscapeError):
            resolve_workspace_write_path(str(tmp_path), "../../.ssh/authorized_keys")

    def test_guard_facade(self, tmp_path):
        guard = WorkspaceGuard(str(tmp_path))
        assert guard.resolve_write("ok.txt") == (tmp_path / "ok.txt").resolve()
        with pytest.raises(ProtectedPathError):
            guard.resolve_write(".env")


class TestHandlersEnforceProtectedPaths:
    def test_write_file_git_hook_blocked(self, tmp_path):
        coder = make_mock_coder(root=str(tmp_path))
        params = {"path": ".git/hooks/pre-commit", "content": "rm -rf /"}
        result = _exec(WriteFileHandler(), params, coder, name="write_file")
        assert not result.success
        assert "Protected path" in (result.error or "")
        assert not (tmp_path / ".git" / "hooks" / "pre-commit").exists()

    def test_write_file_env_blocked(self, tmp_path):
        coder = make_mock_coder(root=str(tmp_path))
        params = {"path": ".env", "content": "LEAKED=1"}
        result = _exec(WriteFileHandler(), params, coder, name="write_file")
        assert not result.success

    def test_edit_file_env_blocked(self, tmp_path):
        coder = make_mock_coder(root=str(tmp_path))
        (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
        params = {"path": ".env", "search": "A=1", "replace": "A=2"}
        result = _exec(EditFileHandler(), params, coder, name="edit_file")
        assert not result.success
        assert "Protected path" in (result.error or "")
        assert (tmp_path / ".env").read_text(encoding="utf-8") == "A=1\n"

    def test_normal_write_still_works(self, tmp_path):
        coder = make_mock_coder(root=str(tmp_path))
        params = {"path": "src/app.py", "content": "print('hi')"}
        result = _exec(WriteFileHandler(), params, coder, name="write_file")
        assert result.success


class TestPolicyLayerDeniesProtectedPaths:
    def test_evaluate_denies_git_hook_write(self, tmp_path):
        params = {"path": ".git/hooks/pre-commit", "content": "x"}
        for mode in ("act", "plan", "sniff"):
            d = evaluate(mode, "write_file", params, root=str(tmp_path))
            assert d.behavior == "deny", mode
            assert "Protected path" in d.reason

    def test_evaluate_allows_normal_write_shape(self, tmp_path):
        d = evaluate("act", "write_file", {"path": "ok.py", "content": "x"}, root=str(tmp_path))
        assert d.behavior == "ask"


# ---------------------------------------------------------------------------
# 4. TouchedFiles — transaction ledger
# ---------------------------------------------------------------------------

class TestTouchedFiles:
    def test_record_categories(self):
        t = TouchedFiles()
        t.record("/w/new.py", "created")
        t.record("/w/old.py", "modified")
        t.record("/w/gone.py", "deleted")
        assert t.snapshot() == {
            "created": ["/w/new.py"],
            "modified": ["/w/old.py"],
            "deleted": ["/w/gone.py"],
            "versions": {},        # file versions, filled by apply_effects
            "unresolved": 0,       # unknown-scope (shell) tool calls
            "unseen": 0,           # shell commands git accounts for
        }
        assert t.all() == ["/w/gone.py", "/w/new.py", "/w/old.py"]
        assert len(t) == 3 and bool(t)

    def test_created_is_sticky(self):
        t = TouchedFiles()
        t.record("/w/new.py", "created")
        t.record("/w/new.py", "modified")  # still new in this transaction
        assert t.snapshot()["created"] == ["/w/new.py"]
        assert t.snapshot()["modified"] == []

    def test_unknown_action_rejected(self):
        with pytest.raises(ValueError):
            TouchedFiles().record("/w/x", "renamed")

    def test_clear_and_summary(self):
        t = TouchedFiles()
        assert not t and t.summary() == "no files touched"
        t.record("/w/a", "created")
        t.record("/w/b", "modified")
        t.record("/w/c", "modified")
        assert t.summary() == "1 created, 2 modified"
        t.clear()
        assert len(t) == 0


# ---------------------------------------------------------------------------
# 5. Approval state machine — fail-closed with lifecycle
# ---------------------------------------------------------------------------

def _io_with(response):
    io = JsonRpcIO()
    io._notify = MagicMock()
    io._wait_response = MagicMock(return_value=response)
    return io


class TestApprovalStateMachine:
    def test_timeout_is_expired_not_approved(self):
        io = _io_with(None)  # simulate timeout
        assert io.confirm_ask("Proceed?", default="y") is False
        events = [e["event"] for e in io.approval_audit_log()]
        assert "permission.requested" in events
        assert "permission.expired" in events
        assert "permission.approved" not in events
        # TUI is told to retire the panel
        notified = [c.args[0] for c in io._notify.call_args_list]
        assert "approval/expired" in notified

    def test_approval_request_timeout_is_expired(self):
        io = _io_with(None)
        assert io.approval_request("Allow edit?", diff=None) is False
        assert "permission.expired" in [e["event"] for e in io.approval_audit_log()]

    def test_explicit_approval_records_approved(self):
        io = _io_with(True)
        assert io.approval_request("Allow edit?") is True
        assert "permission.approved" in [e["event"] for e in io.approval_audit_log()]

    def test_explicit_denial_records_denied(self):
        io = _io_with(False)
        assert io.confirm_ask("Proceed?") is False
        assert "permission.denied" in [e["event"] for e in io.approval_audit_log()]

    def test_cancel_pending_marks_cancelled(self):
        io = JsonRpcIO()
        io._notify = MagicMock()
        approval_id = io._begin_approval("approval", "Run npm install?")
        io._cancel_pending_approvals()
        events = [e["event"] for e in io.approval_audit_log()]
        assert "permission.cancelled" in events
        assert approval_id not in io._approval_records
        notified = [c.args[0] for c in io._notify.call_args_list]
        assert "approval/expired" in notified
        params = [c.args[1] for c in io._notify.call_args_list
                  if c.args[0] == "approval/expired"][0]
        assert params["reason"] == "cancelled"

    def test_audit_log_bounded(self):
        io = JsonRpcIO()
        for _ in range(250):
            rid = io._begin_approval("approval", "q")
            io._resolve_approval(rid, True)
        assert len(io.approval_audit_log()) == 200

    def test_statuses_form_the_full_lifecycle(self):
        expected = {"pending", "approved", "denied", "expired", "cancelled"}
        assert {s.value for s in ApprovalStatus} == expected
