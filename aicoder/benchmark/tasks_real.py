"""Five bugs this project really had — tasks in a repository of ~950 files.

The other tasks are a handful of files each.  Here the workspace is the whole
of AiCoder as it was just before a bug was fixed (``git archive`` of that
commit), the prompt is what a user would have reported, and the reference
solution is the commit that fixed it.

    no answer in reach   the tree predates the fix, and so do its changelog,
                         docs and tests; it gets a history of one commit.  The
                         checkout that runs the benchmark does hold the fix,
                         so a run that names that directory gets a note
    hidden judge         tests the model never sees, run on a COPY of the
                         workspace.  They go through interfaces that were
                         there before the fix, never through what the fix
                         happened to add, and ask only for what the prompt says

They need this repository's own history, which a shallow clone (CI) does not
have, so they are not part of ``ALL_TASKS``: ``--category real-bug``, or by id.
"""
from __future__ import annotations

import functools
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from .tasks import BenchmarkTask

CATEGORY = "real-bug"
REPO = Path(__file__).resolve().parents[2]
_HIDDEN = "aicoder/tests/test_judge_of_the_benchmark.py"


def _git(*args: str) -> bytes:
    proc = subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=str(REPO), capture_output=True,
                          timeout=120, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise RuntimeError("the real-bug tasks need AiCoder's full git history: "
                           + proc.stderr.decode("utf-8", "replace").strip()[:160])
    return proc.stdout


def history_available() -> bool:
    try:
        for base, fix in _COMMITS.values():
            _git("cat-file", "-e", f"{base}^{{tree}}")
            _git("cat-file", "-e", f"{fix}^{{tree}}")
        return True
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def _text(commit: str, path: str) -> str:
    return _git("show", f"{commit}:{path}").decode("utf-8").replace("\r\n", "\n")


def _checkout(base: str):
    def setup(root: Path) -> None:
        with tarfile.open(fileobj=io.BytesIO(_git("archive", "--format=tar", base))) as tar:
            tar.extractall(root, filter="data")

    return setup


def _replaced(text: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        if text.count(old) != 1:
            raise RuntimeError(f"a bad sample no longer fits: {old[:60]!r}")
        text = text.replace(old, new)
    return text


def _judge(tests: str):
    """Run *tests* in a copy of the workspace: it stays as the run left it."""

    def judge(root: Path) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory(prefix="aicoder-judge-", ignore_cleanup_errors=True) as tmp:
            copy = Path(tmp, "w")
            copy.mkdir()
            shutil.copytree(Path(root, "aicoder"), copy / "aicoder", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy(Path(root, "pyproject.toml"), copy)
            hidden = copy / _HIDDEN
            hidden.parent.mkdir(parents=True, exist_ok=True)
            hidden.write_text(tests, encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
            env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", COLUMNS="180")
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", _HIDDEN, "-q", "-p", "no:cacheprovider", "--tb=line", "-rfE"],
                    cwd=str(copy), capture_output=True, encoding="utf-8", errors="replace", timeout=180, env=env,
                    stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                return False, "the judge's tests timed out after 180s"
        if proc.returncode == 0:
            return True, "ok"
        out = (proc.stdout + proc.stderr).strip()
        failed = [line for line in out.splitlines() if line.startswith(("FAILED ", "ERROR "))]
        return False, "\n".join(line.replace(_HIDDEN + "::", "")[:200] for line in failed)[:600] or out[-400:]

    return judge


def looked_outside(result) -> list[str]:
    """``check_run``: a tool call that names the checkout holding the fix."""
    own = str(REPO).replace("\\", "/").rstrip("/").lower()
    for log in Path(result.workspace, ".aicoder", "events").glob("*.jsonl"):
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("kind") != "tool_call":
                continue
            said = json.dumps(event.get("payload"), ensure_ascii=False).replace("\\\\", "/").replace("\\", "/").lower()
            said = said.replace(f"{own}/.venv", "")  # the interpreter lives there: no look at the source
            if any(mark in said for mark in (f"{own}/", f'{own}"', f"{own} ", f"../{REPO.name.lower()}/")):
                return ["a tool call names the AiCoder checkout, which holds the fix: read the log before counting this run"]
    return []


# ---------------------------------------------------------------------------
# the hidden tests
# ---------------------------------------------------------------------------

SEARCH_JUDGE = r'''
import os
import shutil
from types import SimpleNamespace

import pytest

from aicoder.tools.handlers.search_files_handler import SearchFilesHandler
from aicoder.tools.result import ToolCall


def without_ripgrep(tmp_path):
    """PATH without ripgrep and with everything else."""
    dirs = []
    for index, name in enumerate(os.environ["PATH"].split(os.pathsep)):
        if not name or not os.path.isdir(name) or not shutil.which("rg", path=name):
            dirs.append(name)
        elif os.name != "nt":
            other = tmp_path / f"bin{index}"
            other.mkdir()
            for entry in os.listdir(name):
                if entry != "rg":
                    (other / entry).symlink_to(os.path.join(name, entry))
            dirs.append(str(other))
    return os.pathsep.join(dirs)


@pytest.fixture(params=["as installed", "without ripgrep"])
def search(request, tmp_path, monkeypatch):
    if request.param == "without ripgrep":
        monkeypatch.setenv("PATH", without_ripgrep(tmp_path))
        assert shutil.which("rg") is None
    root = tmp_path / "ws"
    for name, text in {"src/a.py": "def truncate(x):\n    return x[:100]\n",
                       "src/deep/b.py": "class Truncator:\n    pass\n",
                       "src/view.tsx": "const truncate = 1\n", "c.py": "nothing\n"}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    coder = SimpleNamespace(root=str(root), abs_root_path=lambda p: str(root / p))

    def run(regex, file_pattern=""):
        result = SearchFilesHandler().execute(
            ToolCall(name="search_files", params={"path": ".", "regex": regex, "file_pattern": file_pattern}), coder)
        assert result.success, result.error
        return {n for n in ("a.py", "b.py", "view.tsx", "c.py") if n in result.output}

    return run


def test_alternation_with_a_file_type(search):
    assert search("truncat|Truncator", "*.py") == {"a.py", "b.py"}


def test_digits_with_a_file_type(search):
    assert search(r"\[:\d+\]", "*.py") == {"a.py"}


def test_other_searches_stay_as_they_are(search):
    assert search("truncat|Truncator") == {"a.py", "b.py", "view.tsx"}
    assert search("truncate", "*.tsx") == {"view.tsx"}
    assert search("no such text", "*.py") == set()
'''

COST_JUDGE = r'''
from types import SimpleNamespace

import pytest

from aicoder.observability.cost import annotate_stats_with_cost, estimate_cost
from aicoder.observability.usage import ModelCallStats, format_usage

PRICES = {"flash": (3e-07, 1.2e-06), "plain": (1e-06, 2e-06), "unpriced": (0.0, 0.0)}


@pytest.fixture(autouse=True)
def prices(monkeypatch):
    import aicoder.llm

    def info(model, *_a, **_k):
        return {"input_cost_per_token": PRICES[model][0], "output_cost_per_token": PRICES[model][1]}

    def per_token(model="", prompt_tokens=0, completion_tokens=0, **_k):
        return PRICES[model][0] * prompt_tokens, PRICES[model][1] * completion_tokens

    monkeypatch.setattr(aicoder.llm, "litellm", SimpleNamespace(get_model_info=info, cost_per_token=per_token))


def test_the_cost_of_a_call():
    assert estimate_cost("plain", 1_000_000, 1_000_000).cost_usd == pytest.approx(3.0)
    assert estimate_cost("flash", 87_947, 1_255).cost_usd == pytest.approx(0.02789, abs=1e-5)


def test_the_figure_a_reader_sees():
    stats = ModelCallStats(model="flash", input_tokens=87_947, output_tokens=1_255)
    annotate_stats_with_cost(stats)
    line = format_usage({"model_calls": 7, "input_tokens": 87_947, "output_tokens": 1_255,
                         "token_quality": "measured", "cost_usd": stats.cost_usd})
    assert line.endswith("$0.0279")


def test_a_known_cost_is_shown_as_it_is():
    line = format_usage({"model_calls": 1, "input_tokens": 1, "output_tokens": 1,
                         "token_quality": "measured", "cost_usd": 0.5})
    assert line.endswith("$0.5000")


def test_no_price_is_unknown():
    assert estimate_cost("unpriced", 1000, 1000) is None
    assert estimate_cost("not in the table", 1000, 1000) is None
'''

PATHS_JUDGE = r'''
import pytest

from aicoder.approval import ApprovalController
from aicoder.permission_service import evaluate


@pytest.fixture
def root(tmp_path):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "a.txt").write_text("x")
    return ws


def behavior(command, root, mode="act"):
    return evaluate(mode, "run_shell", {"command": command}, approval=ApprovalController(), root=str(root)).behavior


@pytest.mark.parametrize("command", [
    "mkdir new", "mkdir -p a/b/c d", "touch a.txt", "touch b_1.py sub/c.txt", "touch sub/../b.txt"])
def test_inside_the_workspace_needs_no_prompt(command, root):
    assert behavior(command, root) == "allow"
    assert behavior(command, root, "sniff") == "deny"


@pytest.mark.parametrize("command", [
    "mkdir ../out", "mkdir -p ../out/deep", "touch ../x", "touch a.txt ../x", "touch sub/../../x",
    "mkdir /aicoder-out", "touch ~/.bashrc", "mkdir $HOME/x", 'touch "../x"', "touch '../x'"])
def test_outside_the_workspace_asks(command, root):
    assert behavior(command, root) == "ask"


@pytest.mark.parametrize("command", ["touch .git/hooks/pre-commit", "touch .env"])
def test_a_protected_path_asks(command, root):
    assert behavior(command, root) == "ask"
'''

ORDER_JUDGE = r'''
from types import SimpleNamespace

import pytest

from aicoder.graph.nodes import permission_node
from aicoder.tools.executor import ToolCoordinator, ToolExecutor
from aicoder.tools.handlers.run_shell_handler import RunShellHandler
from aicoder.tools.result import ExecutionState


class IO:
    def __init__(self, no=()):
        self.no = no

    def tool_output(self, *_a, **_k): ...
    def tool_error(self, *_a, **_k): ...
    def tool_warning(self, *_a, **_k): ...

    def confirm_ask(self, *a, **k):
        return not any(word in str((a, k)) for word in self.no)


@pytest.fixture
def after_permission(tmp_path):
    (tmp_path / "sub").mkdir()

    def run(commands, no=()):
        coordinator = ToolCoordinator()
        coordinator.register(RunShellHandler())
        coder = SimpleNamespace(root=str(tmp_path), io=IO(no), _approval=None, tool_coordinator=coordinator,
                                cur_messages=[], tool_exec_state=ExecutionState(mode="act"))
        coder.tool_executor = ToolExecutor(coordinator, coder)
        state = {"_coder": coder, "mode": "act", "session_id": "judge", "pending_tool_calls": [
            {"name": "run_shell", "params": {"command": c}, "tool_call_id": f"call-{i}"} for i, c in enumerate(commands)]}
        return [c["params"]["command"] for c in permission_node(state)["pending_tool_calls"]]

    return run


@pytest.mark.parametrize("commands", [
    ["cd sub", "touch x"],
    ["touch first", "cd sub", "touch x", "cd ..", "touch last"],
    ["pip --version", "touch a", "touch b", "pip list"],
    ["touch a", "touch b"],
    ["touch same", "cd sub", "touch same"],
])
def test_the_order_the_model_made(after_permission, commands):
    assert after_permission(commands) == commands


def test_a_refused_call_is_left_out(after_permission):
    assert after_permission(["touch a", "pip list", "cd sub", "touch b"], no=["pip"]) == ["touch a", "cd sub", "touch b"]
'''

SWITCH_JUDGE = r'''
import io as stdio
import json
from types import SimpleNamespace

from aicoder.coders.base_coder import Coder
from aicoder.models import Model
from aicoder.rpc_io import JsonRpcIO


def session(tmp_path, monkeypatch, *messages, **options):
    """A TUI session over the wire: (the coder each prompt reached, what the TUI was told)."""
    monkeypatch.chdir(tmp_path)
    asked = []

    def run(self, with_message=None, **_k):
        asked.append(SimpleNamespace(
            text=with_message, model=self.main_model.name, mode=self.tool_exec_state.mode,
            history=list(self.done_messages), repo=getattr(self, "repo", None), root=str(self.root),
            session_id=getattr(self, "session_id", None), auto_commits=self.auto_commits))
        return None

    monkeypatch.setattr(Coder, "run", run)
    out = stdio.StringIO()
    out.close = lambda: None
    lines = [*messages, {"method": "input/submit", "params": {"text": "/quit"}}]
    rpc = JsonRpcIO(reader=stdio.StringIO("".join(json.dumps(m) + "\n" for m in lines)), writer=out)
    coder = Coder.create(main_model=Model("gpt-4o"), io=rpc, **options)
    coder.session_id, coder.repo = "s1", REPOSITORY
    coder.done_messages = [{"role": "user", "content": "remember 42"}]
    rpc.serve(coder)
    return asked, [json.loads(line) for line in out.getvalue().splitlines()]


REPOSITORY = SimpleNamespace(name="the repository")


def say(text):
    return {"method": "input/submit", "params": {"text": text}}


SWITCHES = {
    "from the list": {"method": "model/switch", "params": {"model": "deepseek/deepseek-flash"}},
    "by command": say("/model deepseek/deepseek-flash"),
}


def test_the_session_goes_on_with_the_other_model(tmp_path, monkeypatch):
    for how, switch in SWITCHES.items():
        asked, told = session(tmp_path, monkeypatch, say("/plan"), switch, say("which number?"), auto_commits=False)
        assert not [m for m in told if m["method"] == "error"], how
        [prompt] = asked
        assert prompt.model == "deepseek/deepseek-flash", how
        assert prompt.mode == "plan", how
        assert {"role": "user", "content": "remember 42"} in prompt.history, how
        assert prompt.repo is REPOSITORY and prompt.session_id == "s1", how
        assert prompt.auto_commits is False, how


def test_the_tui_is_told_the_same(tmp_path, monkeypatch):
    _, told = session(tmp_path, monkeypatch, say("/plan"), SWITCHES["from the list"])
    status = [m["params"] for m in told if m["method"] == "status/update"][-1]
    assert (status["model"], status["mode"], status["session_id"]) == ("deepseek/deepseek-flash", "plan", "s1")
'''

# ---------------------------------------------------------------------------
# the tasks
# ---------------------------------------------------------------------------

#: id -> (the commit before the fix, the fix)
_COMMITS = {
    "real_search_misses": ("2df0f3b", "cf95cde"),
    "real_cost_is_zero": ("18b6057", "89cd5a4"),
    "real_writes_outside": ("29993b7", "7f09849"),
    "real_call_order": ("0dc63ba", "665c64b"),
    "real_model_switch": ("458ead9", "c12cde6"),
}
_SEARCH = "aicoder/tools/handlers/search_files_handler.py"
_COST = "aicoder/observability/cost.py"
_USAGE = "aicoder/observability/usage.py"
_POLICY = "aicoder/shell_policy.py"
_NODES = "aicoder/graph/nodes.py"
_RPC = "aicoder/rpc_io.py"
_COMMANDS = "aicoder/commands.py"


@functools.lru_cache(maxsize=1)
def tasks() -> tuple[BenchmarkTask, ...]:
    """The five tasks.  Raises RuntimeError without the history they come from."""
    before = {task_id: functools.partial(_text, base) for task_id, (base, _) in _COMMITS.items()}

    def make(task_id: str, description: str, prompt: str, judge: str, files: tuple[str, ...],
             bad_samples: list[dict[str, str]]) -> BenchmarkTask:
        base, fix = _COMMITS[task_id]
        return BenchmarkTask(
            id=task_id, category=CATEGORY, description=description, prompt=prompt, tags=["bugfix", "real"],
            setup=_checkout(base), solved={path: _text(fix, path) for path in files}, bad_samples=bad_samples,
            validate=_judge(judge), required_checks=("syntax_check",), git=True, own_project=True,
            check_run=looked_outside)

    search, cost = before["real_search_misses"](_SEARCH), before["real_cost_is_zero"](_COST)
    policy, nodes = before["real_writes_outside"](_POLICY), before["real_call_order"](_NODES)
    return (
        make("real_search_misses", "搜索工具漏报：明明有匹配，却说没有",
             "Agent 的 search_files 工具会漏报。项目里明明有 truncate 和 Truncator，用正则 truncat|Truncator、"
             "文件类型 *.py 去搜，却返回 No matches found；去掉文件类型就能搜到。没装 ripgrep 的机器上也搜不到，"
             "而且带 \\d+ 的正则同样漏报。请找出原因并修好，两种机器上都要能搜到，其他搜索的结果不要变。",
             SEARCH_JUDGE, (_SEARCH,), [
                 {_SEARCH: _replaced(search, (  # ripgrep alone; without it the answer is still wrong
                     "args.insert(-2, \"--glob\")\n            args.insert(-2, file_pattern)",
                     "args[-1:-1] = [\"--glob\", file_pattern]"))},
                 {_SEARCH: _replaced(search, ('"-rn", "--max', '"-rnE", "--max'))},
             ]),
        make("real_cost_is_zero", "真实模型的费用总显示 $0.0000",
             "用真实模型跑任务，结尾的用量行总是显示 $0.0000。最近一次用了 87947 个输入 Token、1255 个输出 Token，"
             "这个型号每百万 Token 输入 0.3 美元、输出 1.2 美元，应该显示 $0.0279。请找出原因并修好。"
             "价格未知的型号仍要算作未知，不能显示成 0。",
             COST_JUDGE, (_COST,), [
                 {_COST: _replaced(cost, ("/ 1_000_000\n        return", "/ 1_000\n        return"))},
                 {_USAGE: before["real_cost_is_zero"](_USAGE) + (  # the display is scaled, the figure is still wrong
                     "\n\n_format = format_usage\n\n\ndef format_usage(usage):\n"
                     "    return _format({**usage, \"cost_usd\": (usage.get(\"cost_usd\") or 0) * 1_000_000})\n")},
             ]),
        make("real_writes_outside", "mkdir / touch 不询问就写到工作区外",
             "ACT 模式下，模型执行 mkdir ../out 或 touch ~/.bashrc 时没有询问我就直接执行了，在工作区外面建了东西。"
             "mkdir 和 touch 只有目标都在工作区内时才可以自动执行；目标在工作区外，或是 .git、.env 这类受保护的路径时，"
             "必须先问我，不管路径是怎么写的（~、$HOME、引号等）。工作区内的普通创建仍然不用问。请修好。",
             PATHS_JUDGE, (_POLICY, "aicoder/approval.py", "aicoder/permission_service.py", _NODES,
                           "aicoder/tools/executor.py", "aicoder/tools/handlers/run_shell_handler.py",
                           "aicoder/tools/shell_session.py"), [
                 {_POLICY: _replaced(policy, ("    if head in _ACT_ROUTINE_COMMANDS:\n",  # only the obvious spelling
                                              "    if head in _ACT_ROUTINE_COMMANDS and not any(t.startswith((\"..\", \"/\", \"~\")) "
                                              "for t in tokens[1:]):\n"))},
                 {_POLICY: _replaced(policy, ("    if head in _ACT_ROUTINE_COMMANDS:\n",  # asks about everything
                                              "    if head in _ACT_ROUTINE_COMMANDS and False:\n"))},
             ]),
        make("real_call_order", "同一轮里的命令没有按模型给出的顺序执行",
             "模型在一轮里依次给出 cd sub 和 touch x 两条命令，cd 需要我批准，touch 不需要。我批准之后，"
             "x 却建在了工作区根目录，而不是 sub 里：两条命令的执行顺序反了。同一轮的调用应该按模型给出的顺序执行，"
             "不管哪些需要批准；被我拒绝的那条不执行，其余的顺序不变。请修好。",
             ORDER_JUDGE, (_NODES,), [
                 {_NODES: _replaced(nodes, (  # those that needed an approval first: another wrong order
                     '        "pending_tool_calls": approved,\n',
                     '        "pending_tool_calls": sorted(approved, key=lambda c: c["_approval"] != "user"),\n'))},
                 {_NODES: _replaced(nodes, (  # by the command's text
                     '        "pending_tool_calls": approved,\n',
                     '        "pending_tool_calls": sorted(approved, key=lambda c: str(c["params"])),\n'))},
             ]),
        make("real_model_switch", "在 TUI 里换模型会丢掉会话",
             "在 TUI 里换模型（用 /model 命令或从模型列表里选）之后，会话像是重新开始了：之前的对话模型都不记得，"
             "PLAN 模式变回了能改文件的 ACT 模式，自动提交也不对了。换模型应该只换模型，会话的其他一切都保持原样。请修好。",
             SWITCH_JUDGE, ("aicoder/coders/base_coder.py", _COMMANDS, "aicoder/main.py", _RPC), [
                 {_COMMANDS: _replaced(before["real_model_switch"](_COMMANDS), (  # what the report names, nothing else
                     '"allow_test_changes")', '"allow_test_changes", "done_messages", "tool_exec_state")'))},
                 {_COMMANDS: _replaced(before["real_model_switch"](_COMMANDS), (  # auto-commit is on again
                     '"allow_test_changes")',
                     '"allow_test_changes", "done_messages", "tool_exec_state", "repo", "root", "session_id")'))},
             ]),
    )
