"""mkdir / touch / cat / ls run without a prompt only on paths inside the workspace."""
import os
import sys
from types import SimpleNamespace

import pytest

from aicoder.approval import ApprovalController
from aicoder.permission_service import evaluate
from aicoder.shell_policy import RiskLevel, assess
from aicoder.tools.executor import ToolCoordinator, ToolExecutor
from aicoder.tools.handlers.run_shell_handler import RunShellHandler
from aicoder.tools.result import ExecutionState, ToolCall
from aicoder.tools.shell_session import ShellSession, session_cwd

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell syntax and symlinks")


@pytest.fixture
def root(tmp_path):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "a.txt").write_text("x")
    return ws


def behavior(command, root, mode="act", cwd=None):
    # with the default tiers, as in a real session
    return evaluate(mode, "run_shell", {"command": command}, approval=ApprovalController(),
                    root=str(root), cwd=cwd and str(cwd)).behavior


@pytest.mark.parametrize("command", [
    "mkdir new", "mkdir -p a/b/c d", "mkdir --parents ./x", "touch a.txt", "touch -c a.txt b_1.py",
    "touch sub/../b.txt", "touch 新文件.txt", "mkdir .github",
])
def test_routine_creation_inside_the_workspace_needs_no_prompt(command, root):
    assert behavior(command, root) == "allow"
    assert behavior(command, root, "sniff") == "deny"


@pytest.mark.parametrize("command", [
    "mkdir ../out", "touch ../x", "touch a.txt ../x", "mkdir /tmp/aicoder-out", "MKDIR ../out",
    "touch ~/.bashrc", "mkdir $HOME/x", "mkdir ${HOME}/x", "mkdir %USERPROFILE%/x",
    'touch "../x"', "touch '../x'", r"touch .\./x", "touch {a,../x}", "touch *", "touch ?", "mkdir a,../x",
    "touch .git/hooks/pre-commit", "mkdir -p .aicoder/x", "touch .env", "touch sub/id_rsa",
    "touch -r ../x a.txt", "touch --reference=../x a.txt", "mkdir -m 777 a", "mkdir --mode=777 a",
    "mkdir", "touch -c",
])
def test_anything_else_asks(command, root):
    if sys.platform == "win32" and command.startswith("touch .\\"):
        pytest.skip("a plain path there")
    assert behavior(command, root) == "ask"
    assert assess(command, str(root)).level is not RiskLevel.LOW


def test_an_absolute_path_inside_the_workspace_is_fine(root):
    assert behavior(f"mkdir {root / 'new'}", root) == "allow"
    assert behavior(f"cat {root / 'a.txt'}", root) == "allow"


@pytest.mark.parametrize("command", [
    "cat ~/.ssh/id_rsa", "cat $HOME/.netrc", "cat ${HOME}/.netrc", 'cat "../x"', "cat *", "cat -",
])
@pytest.mark.parametrize("mode,expected", [("act", "ask"), ("plan", "deny"), ("sniff", "deny")])
def test_cat_of_an_expanded_path_is_not_automatic(command, mode, expected, root):
    assert behavior(command, root, mode) == expected
    assert behavior("cat a.txt", root, mode) == "allow"


def test_relative_paths_belong_to_the_directory_the_shell_is_in(root):
    assert behavior("touch x", root, cwd=root.parent) == "ask"
    assert behavior("cat a.txt", root, cwd=root.parent) == "ask"
    assert behavior("cat a.txt", root, "sniff", cwd=root.parent) == "deny"
    assert behavior("touch ../x", root, cwd=root / "sub") == "allow"
    assert behavior("touch ../../x", root, cwd=root / "sub") == "ask"


@posix
def test_a_symlink_out_of_the_workspace_asks(root):
    (root / "link").symlink_to(root.parent)
    (root / "dangling").symlink_to(root.parent / "new")
    for command in ("touch link/x", "mkdir link/x", "cat link/x", "touch dangling"):
        assert behavior(command, root) == "ask"


class _IO:
    def __init__(self):
        self.asked = []

    def tool_output(self, *_a, **_k): ...
    def tool_error(self, *_a, **_k): ...
    def tool_warning(self, *_a, **_k): ...

    def confirm_ask(self, text, *_a, **_k):
        self.asked.append(text)
        return False


@posix
def test_the_executor_follows_the_shell(root):
    coordinator = ToolCoordinator()
    coordinator.register(RunShellHandler())
    coder = SimpleNamespace(root=str(root), io=_IO(), _approval=None)
    executor = ToolExecutor(coordinator, coder)
    executor.execute(ToolCall(name="run_shell", params={"command": "cd .."}), skip_permission=True)
    assert os.path.realpath(session_cwd(coder)) == os.path.realpath(root.parent)

    result = executor.execute(ToolCall(name="run_shell", params={"command": "touch stray"}))
    assert result.rejected and coder.io.asked
    assert not (root.parent / "stray").exists()


def test_a_call_judged_before_the_shell_moved_is_judged_again(root):
    """`cd ..` (approved) and `touch x` in one round: judged together."""
    from aicoder.graph.nodes import _no_longer_auto_approved

    coder = SimpleNamespace(root=str(root), _approval=None, _shell_session=ShellSession(str(root)))
    call = {"name": "run_shell", "params": {"command": "touch x"}, "_approval": "policy"}
    assert _no_longer_auto_approved({"mode": "act"}, coder, call) == ""
    coder._shell_session.cwd = str(root.parent)
    assert "Not executed" in _no_longer_auto_approved({"mode": "act"}, coder, call)
    # what the user approved is not asked for again
    assert _no_longer_auto_approved({"mode": "act"}, coder, {**call, "_approval": "user"}) == ""


def _coder_whose_user_says_yes(root):
    coordinator = ToolCoordinator()
    coordinator.register(RunShellHandler())
    coder = SimpleNamespace(root=str(root), io=_IO(), _approval=None, tool_coordinator=coordinator,
                            cur_messages=[], tool_exec_state=ExecutionState(mode="act"))
    coder.io.confirm_ask = lambda *_a, **_k: True
    coder.tool_executor = ToolExecutor(coordinator, coder)
    return coder


def _round(coder, *commands):
    return {"_coder": coder, "mode": "act", "session_id": "shell-paths", "pending_tool_calls": [
        {"name": "run_shell", "params": {"command": c}, "tool_call_id": c} for c in commands
    ]}


@posix
def test_a_round_that_moves_the_shell_first(root):
    from aicoder.graph.nodes import execute_tool_node, permission_node

    coder = _coder_whose_user_says_yes(root)
    state = _round(coder, "cd ..", "touch stray")
    state.update(permission_node(state))
    seen = {o["tool_call_id"]: o for o in execute_tool_node(state)["tool_observations"]}
    assert seen["cd .."]["success"], seen
    assert not seen["touch stray"]["success"] and "Not executed" in seen["touch stray"]["error"]
    assert not (root.parent / "stray").exists()


@posix
def test_a_round_runs_in_the_order_it_was_made(root):
    """`cd` needs an approval, `touch` does not: that must not change the order."""
    from aicoder.graph.nodes import execute_tool_node, permission_node

    coder = _coder_whose_user_says_yes(root)
    commands = ["touch first", "cd sub", "touch x", "cd ..", "touch last"]
    state = _round(coder, *commands)
    state.update(permission_node(state))
    calls = state["pending_tool_calls"]
    assert [c["tool_call_id"] for c in calls] == commands
    assert [c["_approval"] for c in calls] == ["policy", "user", "policy", "user", "policy"]
    observations = execute_tool_node(state)["tool_observations"]
    assert all(o["success"] for o in observations), observations
    assert (root / "sub" / "x").exists() and not (root / "x").exists()
    assert (root / "first").exists() and (root / "last").exists()


@pytest.mark.parametrize("command", [
    "ls", "ls -la", "ls -lah --color=auto sub", "ls sub a.txt", "ls sub/..", "ls -R", "ls -- sub", "LS sub", "dir", "dir sub",
])
def test_listing_the_workspace_needs_no_prompt(command, root):
    assert behavior(command, root) == behavior(command, root, "sniff") == "allow"


@pytest.mark.parametrize("command", [
    "ls ..", "ls -la ../", "ls /", "ls sub ../..", "ls ~", "ls ~/.ssh", "ls $HOME", "ls -l$X", "ls --color=$X", "ls %USERPROFILE%",
    'ls ".."', "ls *", "ls {sub,..}", "ls -LR", "ls -L sub", "ls -R --dereference", "ls --deref", "dir ..", "dir -L",
])
def test_listing_anything_else_is_not_automatic(command, root):
    assert behavior(command, root) == "ask"
    assert behavior(command, root, "plan") == behavior(command, root, "sniff") == "deny"


def test_a_bare_ls_lists_the_directory_the_shell_is_in(root):
    assert behavior("ls -la", root, cwd=root / "sub") == "allow"
    assert behavior("ls ..", root, cwd=root / "sub") == "allow"
    assert behavior("ls -la", root, cwd=root.parent) == "ask"
    assert behavior("ls", root, "sniff", cwd=root.parent) == "deny"


@pytest.mark.parametrize("command", ["dir /b", "dir /s /a:h /o-n sub"])
def test_a_slash_is_a_switch_only_to_cmd(command, root, monkeypatch):
    monkeypatch.setattr("aicoder.shell_policy.sys.platform", "linux")
    assert behavior(command, root) == "ask"
    monkeypatch.setattr("aicoder.shell_policy.sys.platform", "win32")
    assert behavior(command, root) == "allow"
    assert behavior("dir /b ..", root) == behavior("ls /b", root) == "ask"


@posix
def test_ls_of_a_symlink_out_of_the_workspace_asks(root):
    (root / "out").symlink_to(root.parent)
    assert behavior("ls out", root) == behavior("ls out/", root) == "ask"
