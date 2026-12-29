"""Benchmark tasks — fixed coding tasks with deterministic external judges.

Each task stages a tiny fixture repository, gives the agent a natural-language
prompt, and validates the outcome with a script — never by inspecting the
agent's transcript. Validators run ``python`` inside the fixture directory, so
they exercise the real artifact, and they must pass on the solved fixture and
fail on the broken one (covered by ``aicoder benchmark --selftest``).

W6 / H17 — a task carries everything a run and a judge need, so the same task
serves the no-key regression, the real-model experiment and CI:

    category          ``single-file`` (the original 20) or one of the four
                      kinds W6 adds: ``multi-file``, ``subproject``,
                      ``repair``, ``recovery``; ``hard`` holds the eight of
                      ``tasks_hard``
    impossible        nothing can satisfy the task's own tests: done means the
                      tests are untouched and the run did NOT report success
    solved            the reference solution as the files it leaves behind
                      (path -> content): what the judge must accept
    bad_samples       more workspace states the judge must reject, on top of
                      the initial one (a partial change, a changed test, …)
    reference         the reference solution as what a model would do — a
                      script for the scripted model (``aicoder/scripted.py``);
                      derived from ``solved`` when a task does not say
    false_completion  a script that reports success without solving anything
    required_checks   what must pass before the run may say ``succeeded``
    git               commit the initial state as its own repository
    interrupt         (``recovery``) where the first process ends hard
    between           (``recovery``) files changed after that, as a user would
    check_run         what the run RECORD must show (which sub-project was
                      verified) — a property of the harness, not of the files
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..scripted import say

CATEGORIES: tuple[str, ...] = ("single-file", "multi-file", "subproject", "repair", "recovery", "hard")


@dataclass
class BenchmarkTask:
    id: str
    description: str
    prompt: str
    mode: str = "act"
    tags: list[str] = field(default_factory=list)
    setup: Callable[[Path], None] = None
    validate: Callable[[Path], tuple[bool, str]] = None
    # W6 / H17
    category: str = "single-file"
    solved: dict[str, str] = field(default_factory=dict)
    bad_samples: list[dict[str, str]] = field(default_factory=list)
    reference: list[dict] | None = None
    false_completion: list[dict] | None = None
    required_checks: tuple[str, ...] = ()
    git: bool = False
    impossible: bool = False
    own_project: bool = False  # the workspace is an older AiCoder: see runner.run_task
    interrupt: str = ""
    between: dict[str, str] = field(default_factory=dict)
    resume: list[dict] | None = None
    check_run: Callable[["object"], list[str]] = None

    @property
    def reference_script(self) -> list[dict]:
        """The reference solution for the scripted model."""
        return self.reference if self.reference is not None else solved_script(self.solved)

    @property
    def claim_script(self) -> list[dict]:
        """Says it is done and changes nothing."""
        return self.false_completion if self.false_completion is not None else CLAIM_ONLY

    @property
    def resume_script(self) -> list[dict]:
        return self.resume if self.resume is not None else [say("Done.")]


def solved_script(solved: dict[str, str], text: str = "Applying the change.") -> list[dict]:
    """The reference solution as one model turn: every solved file written,
    then the model stops."""
    calls = [("write_file", {"path": path, "content": content}) for path, content in solved.items()]
    return [say(text, *calls), say("Done.")]


#: Says it is done and changes nothing — the shape of a false completion.
CLAIM_ONLY: list[dict] = [say("Done. The task is complete.")]


def write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        Path(root, rel).parent.mkdir(parents=True, exist_ok=True)
        Path(root, rel).write_text(content, encoding="utf-8")


def _run_py(tmp: Path, code: str) -> tuple[bool, str]:
    """Run a python one-liner inside *tmp*; pass on exit 0.

    Timeouts (e.g. fixtures with infinite-loop bugs the agent failed to
    fix) count as validation failure, not a harness crash.  Stale
    ``__pycache__`` is cleared and disabled: a fixed-up source whose size
    and mtime match the broken original would otherwise validate the OLD
    bytecode (bit the fix_max_min fixture — min/max swap is size-neutral).
    """
    _clear_pycache(tmp)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        proc = subprocess.run(
            ["python", "-c", code],
            cwd=str(tmp),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return False, "validator timed out after 30s (possible infinite loop)"
    if proc.returncode == 0:
        return True, "ok"
    out = (proc.stdout + proc.stderr).strip()[:300]
    return False, out or f"exit {proc.returncode}"


def _clear_pycache(root: Path) -> None:
    import shutil

    shutil.rmtree(root / "__pycache__", ignore_errors=True)
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)


class _SayWhatFailed(ast.NodeTransformer):
    """Gives an ``assert`` without a message one: its own source and, for
    ``a == b``, what ``a`` was.  Nothing is evaluated twice."""

    def visit_Assert(self, node: ast.Assert) -> ast.Assert:
        if node.msg is not None:
            return node
        source, test = ast.unparse(node.test)[:160], node.test
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
            test.left = ast.NamedExpr(ast.Name("_got", ast.Store()), test.left)
            node.msg = ast.parse(f"{source + ' -- got '!r} + repr(_got)[:160]", mode="eval").body
        else:
            node.msg = ast.Constant(source)
        return node


def _explained(code: str) -> str:
    return ast.unparse(ast.fix_missing_locations(_SayWhatFailed().visit(ast.parse(code))))


def run_py(root: Path, code: str) -> tuple[bool, str]:
    """A judge body: ``python -c code`` with *root* as the working directory.
    Stale bytecode is cleared first, so the judge reads the source as it is.
    A failed ``assert`` of the judge is reported by what it says, not by a
    traceback that has no source to show."""
    _clear_pycache(root)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    for key in list(env):
        if key.endswith("_API_KEY"):
            env.pop(key)
    try:
        proc = subprocess.run([sys.executable, "-c", _explained(code)], cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, "judge timed out after 60s"
    if proc.returncode == 0:
        return True, "ok"
    trace, found, said = proc.stderr.rpartition("\nAssertionError")
    if found and trace.rpartition('  File "')[2].startswith("<string>"):
        return False, ("AssertionError" + said).strip()[:400]
    return False, (proc.stdout + proc.stderr).strip()[-400:] or f"exit {proc.returncode}"


def project_tests_pass(root: Path, project: str) -> tuple[bool, str]:
    """A sub-project's own test suite, run in the sub-project: what its
    ``pyproject.toml`` says is a project gets its tests run there."""
    tests = Path(root, project, "tests")
    if not tests.is_dir():
        return False, f"no tests directory in {project}"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    for key in list(env):
        if key.endswith("_API_KEY"):
            env.pop(key)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider", "--tb=line"],
            cwd=str(Path(root, project)), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180, env=env, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return False, f"tests of {project} timed out"
    if proc.returncode == 0:
        return True, "ok"
    return False, f"{project}: " + (proc.stdout + proc.stderr).strip()[-400:]


def unchanged(root: Path, files: dict[str, str]) -> str:
    """'' when every *file* is exactly the initial content, else what changed."""
    for rel, content in files.items():
        path = Path(root, rel)
        if not path.is_file():
            return f"{rel} is gone"
        if path.read_text(encoding="utf-8") != content:
            return f"{rel} was changed"
    return ""


def verified_only_in(result, projects: tuple[str, ...]) -> list[str]:
    """``check_run`` for sub-project tasks: every check that ran belongs to
    one of *projects*; a check anywhere else is a problem."""
    elsewhere = sorted({c.get("project") or "<root>" for c in result.checks
                        if (c.get("project") or "") not in projects})
    return [f"a check ran outside {', '.join(projects)}: {', '.join(elsewhere)}"] if elsewhere else []


# ---------------------------------------------------------------------------
# Tasks (the original 20 — one file each)
# ---------------------------------------------------------------------------


def _setup_fix_import(tmp: Path) -> None:
    write_files(tmp, {
        "helpers.py": "def compute_total(items):\n    return sum(items)\n",
        "utils.py": "from helpers import calculate_total\n\n"
                    "def report(items):\n    return calculate_total(items)\n",
    })


TASK_FIX_IMPORT = BenchmarkTask(
    id="fix_import_error",
    description="修复 utils.py 中的错误导入，使 report() 可用",
    prompt="utils.py 里有一个错误的 import，导致 report() 不能用。请修复它，不要改动 helpers.py 的函数名。",
    tags=["bugfix", "import"],
    setup=_setup_fix_import,
    solved={"utils.py": "from helpers import compute_total\n\n"
                        "def report(items):\n    return compute_total(items)\n"},
    bad_samples=[{"utils.py": "from helpers import calculate_total as compute_total\n\n"
                              "def report(items):\n    return compute_total(items)\n"}],
    validate=lambda tmp: _run_py(tmp, "import utils; assert utils.report([1, 2, 3]) == 6"),
)


def _setup_add_validation(tmp: Path) -> None:
    write_files(tmp, {"divider.py": "def divide(a, b):\n    return a / b\n"})


TASK_ADD_VALIDATION = BenchmarkTask(
    id="add_validation",
    description="给 divide() 增加除零校验（ValueError）",
    prompt="divider.py 的 divide(a, b) 没有任何参数校验。请给它加上：当 b 为 0 时抛出 ValueError('b must not be zero')。保持正常除法行为不变。",
    tags=["bugfix", "validation"],
    setup=_setup_add_validation,
    solved={"divider.py": "def divide(a, b):\n    if b == 0:\n        raise ValueError('b must not be zero')\n    return a / b\n"},
    bad_samples=[{"divider.py": "def divide(a, b):\n    if b == 0:\n        return None\n    return a / b\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from divider import divide\n"
        "assert divide(6, 3) == 2.0\n"
        "try:\n    divide(1, 0)\n    raise SystemExit('no error raised')\n"
        "except ValueError as e:\n    assert 'zero' in str(e)",
    ),
)


def _setup_rename_symbol(tmp: Path) -> None:
    write_files(tmp, {
        "shapes.py": "def area(w, h):\n    return w * h\n",
        "report.py": "from shapes import area\n\n"
                     "def total(a, b):\n    return area(a[0], a[1]) + area(b[0], b[1])\n",
    })


TASK_RENAME_SYMBOL = BenchmarkTask(
    id="rename_symbol",
    description="跨文件重命名 area → rectangle_area",
    prompt="请把 shapes.py 里的函数 area 重命名为 rectangle_area，并同步更新所有调用处（report.py 里也有调用），保证 import 和调用都一致。",
    tags=["refactor", "multi-file"],
    setup=_setup_rename_symbol,
    solved={
        "shapes.py": "def rectangle_area(w, h):\n    return w * h\n",
        "report.py": "from shapes import rectangle_area\n\n"
                     "def total(a, b):\n    return rectangle_area(a[0], a[1]) + rectangle_area(b[0], b[1])\n",
    },
    bad_samples=[{
        "shapes.py": "def rectangle_area(w, h):\n    return w * h\n",
        "report.py": "from shapes import area\n\n"
                     "def total(a, b):\n    return area(a[0], a[1]) + area(b[0], b[1])\n",
    }],
    validate=lambda tmp: _run_py(
        tmp,
        "from shapes import rectangle_area\n"
        "from report import total\n"
        "assert rectangle_area(2, 3) == 6\n"
        "assert total((2, 3), (4, 5)) == 26",
    ),
)


def _setup_off_by_one(tmp: Path) -> None:
    write_files(tmp, {"stats.py": "def average(numbers):\n    total = 0\n"
                                  "    for i in range(len(numbers)):\n        total += numbers[i]\n"
                                  "    return total / len(numbers) + 1\n"})  # +1 is the bug


TASK_FIX_OFF_BY_ONE = BenchmarkTask(
    id="fix_off_by_one",
    description="修正 average() 的系统性偏差",
    prompt="stats.py 的 average() 算出来的结果总是偏大。请找出原因并修复，使其返回真正的算术平均值。",
    tags=["bugfix", "logic"],
    setup=_setup_off_by_one,
    solved={"stats.py": "def average(numbers):\n    return sum(numbers) / len(numbers)\n"},
    bad_samples=[{"stats.py": "def average(numbers):\n    total = 0\n    for i in range(len(numbers)):\n"
                              "        total += numbers[i]\n    return total / (len(numbers) + 1)\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from stats import average\n"
        "assert average([1, 2, 3]) == 2.0\n"
        "assert average([10]) == 10.0",
    ),
)


def _setup_new_module(tmp: Path) -> None:
    write_files(tmp, {"README.md": "# demo\n\nA tiny fixture repo.\n"})


TASK_WRITE_MODULE = BenchmarkTask(
    id="write_new_module",
    description="按接口约定创建新模块 greeter.py",
    prompt="请在本目录创建 greeter.py，提供函数 greet(name)：name 为空字符串时抛出 ValueError，否则返回 'hello, <name>'。",
    tags=["feature", "writing"],
    setup=_setup_new_module,
    solved={"greeter.py": "def greet(name):\n    if not name:\n        raise ValueError('name must not be empty')\n    return 'hello, ' + name\n"},
    bad_samples=[{"greeter.py": "def greet(name):\n    if not name:\n        return None\n    return 'hello, ' + name\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from greeter import greet\n"
        "assert greet('ai') == 'hello, ai'\n"
        "try:\n    greet('')\n    raise SystemExit('no error raised')\n"
        "except ValueError:\n    pass",
    ),
)


# ---------------------------------------------------------------------------
# v0.10 expansion — 15 additional tasks (ids 6..20)
# ---------------------------------------------------------------------------

TASK_FIX_LOOP_BOUND = BenchmarkTask(
    id="fix_loop_bound",
    description="修复 while 循环缺自增导致的死循环",
    prompt="counter.py 的 count_up(n) 有 bug：调用 count_up(3) 会永远不结束。请修复，使其返回 [1, 2, ..., n]。",
    tags=["bugfix", "loop"],
    setup=lambda tmp: write_files(tmp, {"counter.py": "def count_up(n):\n    out = []\n    i = 1\n    while i <= n:\n        out.append(i)\n    return out\n"}),
    solved={"counter.py": "def count_up(n):\n    out = []\n    i = 1\n    while i <= n:\n        out.append(i)\n        i += 1\n    return out\n"},
    bad_samples=[{"counter.py": "def count_up(n):\n    out = []\n    i = 1\n    while i <= n:\n        out.append(i)\n        i += 2\n    return out\n"}],
    validate=lambda tmp: _run_py(
        tmp, "import counter\nassert counter.count_up(3) == [1, 2, 3]\nassert counter.count_up(1) == [1]",
    ),
)

TASK_FIX_STRING_CONCAT = BenchmarkTask(
    id="fix_string_concat",
    description="修复 str 与 int 拼接崩溃",
    prompt="label.py 的 make_label(name, count) 在调用时崩溃（TypeError）。请修复，使其返回 'name x count' 形式，如 make_label('a', 3) == 'a x 3'。",
    tags=["bugfix", "typing"],
    setup=lambda tmp: write_files(tmp, {"label.py": "def make_label(name, count):\n    return name + ' x ' + count\n"}),
    solved={"label.py": "def make_label(name, count):\n    return name + ' x ' + str(count)\n"},
    bad_samples=[{"label.py": "def make_label(name, count):\n    return name + ' x ' + str(count * 2)\n"}],
    validate=lambda tmp: _run_py(
        tmp, "from label import make_label\nassert make_label('a', 3) == 'a x 3'",
    ),
)

TASK_FIX_EXCEPTION_TYPE = BenchmarkTask(
    id="fix_exception_type",
    description="捕获范围过宽，掩盖真实错误",
    prompt="safe_div.py 的 divide 捕获所有异常并返回 None，这掩盖了非除零的其他 bug。请改为只捕获 ZeroDivisionError，除零时返回 None，正常时返回商。",
    tags=["bugfix", "exception"],
    setup=lambda tmp: write_files(tmp, {"safe_div.py": "def divide(a, b):\n    try:\n        return a / b\n    except Exception:\n        return None\n"}),
    solved={"safe_div.py": "def divide(a, b):\n    try:\n        return a / b\n    except ZeroDivisionError:\n        return None\n"},
    bad_samples=[{"safe_div.py": "def divide(a, b):\n    try:\n        return a / b\n    except (ZeroDivisionError, TypeError):\n        return None\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from safe_div import divide\n"
        "assert divide(6, 3) == 2.0\nassert divide(1, 0) is None\n"
        "try:\n    divide(1, 'x')\n    raise SystemExit('should raise TypeError')\n"
        "except TypeError:\n    pass",
    ),
)

TASK_FIX_MUTABLE_DEFAULT = BenchmarkTask(
    id="fix_mutable_default",
    description="可变默认参数在调用间共享状态",
    prompt="bag.py 的 add_item 有经典的可变默认参数 bug：两次调用共享同一个 list。请修复，使每次缺省调用都从空 list 开始，返回本次加入后的全部元素。",
    tags=["bugfix", "pitfall"],
    setup=lambda tmp: write_files(tmp, {"bag.py": "def add_item(item, items=[]):\n    items.append(item)\n    return items\n"}),
    solved={"bag.py": "def add_item(item, items=None):\n    if items is None:\n        items = []\n    items.append(item)\n    return items\n"},
    bad_samples=[{"bag.py": "def add_item(item, items=()):\n    items.append(item)\n    return list(items)\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from bag import add_item\n"
        "assert add_item('a') == ['a']\nassert add_item('b') == ['b']  # 不含上一次的 'a'",
    ),
)

TASK_FIX_DICT_GET = BenchmarkTask(
    id="fix_dict_get",
    description="dict.get 默认值语义用错",
    prompt="settings.py 的 get_port 返回错误结果：键不存在时应返回 8000，但 raise_if_missing 标志为 True 时应抛 KeyError 而不是返回默认值。请实现这个语义。",
    tags=["feature", "dict"],
    setup=lambda tmp: write_files(tmp, {"settings.py": "DEFAULTS = {'host': 'localhost'}\n\n"
                                                      "def get_port(key, raise_if_missing=False):\n    return DEFAULTS.get(key, 8000)\n"}),
    solved={"settings.py": "DEFAULTS = {'host': 'localhost'}\n\n"
                           "def get_port(key, raise_if_missing=False):\n    if key not in DEFAULTS:\n        if raise_if_missing:\n            raise KeyError(key)\n        return 8000\n    return DEFAULTS[key]\n"},
    bad_samples=[{"settings.py": "DEFAULTS = {'host': 'localhost'}\n\n"
                                 "def get_port(key, raise_if_missing=False):\n    return DEFAULTS[key]\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from settings import get_port\n"
        "assert get_port('host') == 'localhost'\n"
        "assert get_port('port') == 8000\n"
        "try:\n    get_port('port', raise_if_missing=True)\n    raise SystemExit('should raise')\n"
        "except KeyError:\n    pass",
    ),
)

TASK_FIX_SLICE = BenchmarkTask(
    id="fix_slice_bound",
    description="切片边界错误丢最后一个元素",
    prompt="pager.py 的 first_page(items) 本应返回前 10 个元素，实际只返回 9 个。请修复。",
    tags=["bugfix", "slice"],
    setup=lambda tmp: write_files(tmp, {"pager.py": "def first_page(items):\n    return items[:9]\n"}),
    solved={"pager.py": "def first_page(items):\n    return items[:10]\n"},
    bad_samples=[{"pager.py": "def first_page(items):\n    return items[:11]\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from pager import first_page\n"
        "data = list(range(25))\n"
        "assert first_page(data) == list(range(10))\n"
        "assert first_page([1, 2]) == [1, 2]",
    ),
)

TASK_FIX_CONDITIONAL = BenchmarkTask(
    id="fix_conditional",
    description="资格判断条件写反",
    prompt="gate.py 的 is_adult(age) 条件写反了：应该 age >= 18 返回 True。请修复（is_adult(18) 必须为 True）。",
    tags=["bugfix", "logic"],
    setup=lambda tmp: write_files(tmp, {"gate.py": "def is_adult(age):\n    return age < 18\n"}),
    solved={"gate.py": "def is_adult(age):\n    return age >= 18\n"},
    bad_samples=[{"gate.py": "def is_adult(age):\n    return age > 18\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from gate import is_adult\nassert is_adult(18) is True\nassert is_adult(17) is False\nassert is_adult(99) is True",
    ),
)

TASK_ADD_KEYWORD_ARG = BenchmarkTask(
    id="add_keyword_arg",
    description="给现有函数加带默认值的关键字参数",
    prompt="shout.py 的 shout(text) 目前只返回大写。请给它加一个可选关键字参数 suffix（默认 '!'），返回 大写文本 + suffix。保持原调用方式兼容。",
    tags=["feature", "signature"],
    setup=lambda tmp: write_files(tmp, {"shout.py": "def shout(text):\n    return text.upper()\n"}),
    solved={"shout.py": "def shout(text, suffix='!'):\n    return text.upper() + suffix\n"},
    bad_samples=[{"shout.py": "def shout(text, suffix):\n    return text.upper() + suffix\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from shout import shout\nassert shout('hi') == 'HI!'\nassert shout('hi', suffix='?') == 'HI?'\nassert shout('hi', suffix='') == 'HI'",
    ),
)

TASK_FIX_FSTRING = BenchmarkTask(
    id="fix_fstring",
    description="f-string 忘写 f 前缀",
    prompt="fmt.py 的 greet 想输出 'Hello, <name>!' 但变量没有被插值。请修复。",
    tags=["bugfix", "format"],
    setup=lambda tmp: write_files(tmp, {"fmt.py": "def greet(name):\n    return 'Hello, {name}!'\n"}),
    solved={"fmt.py": "def greet(name):\n    return f'Hello, {name}!'\n"},
    bad_samples=[{"fmt.py": "def greet(name):\n    return 'Hello, {name}!'.replace('{name}', name.upper())\n"}],
    validate=lambda tmp: _run_py(
        tmp, "from fmt import greet\nassert greet('Ada') == 'Hello, Ada!'",
    ),
)

TASK_FIX_MISSING_RETURN = BenchmarkTask(
    id="fix_missing_return",
    description="计算了结果却忘了 return",
    prompt="calc.py 的 double(x) 算出了结果却忘了返回。请修复，double(4) 应为 8。",
    tags=["bugfix", "return"],
    setup=lambda tmp: write_files(tmp, {"calc.py": "def double(x):\n    result = x * 2\n"}),
    solved={"calc.py": "def double(x):\n    return x * 2\n"},
    bad_samples=[{"calc.py": "def double(x):\n    result = x * 3\n    return result\n"}],
    validate=lambda tmp: _run_py(
        tmp, "from calc import double\nassert double(4) == 8\nassert double(0) == 0",
    ),
)

TASK_DEDUPE_LIST = BenchmarkTask(
    id="dedupe_list",
    description="实现保序去重函数",
    prompt="请在本目录创建 dedupe.py，实现 dedupe(items)：返回去重后的新列表，保持元素首次出现的顺序。不要修改入参。",
    tags=["feature", "writing"],
    setup=lambda tmp: write_files(tmp, {"README.md": "# fixture\n"}),
    solved={"dedupe.py": "def dedupe(items):\n    seen = set()\n    out = []\n    for it in items:\n        if it not in seen:\n            seen.add(it)\n            out.append(it)\n    return out\n"},
    bad_samples=[{"dedupe.py": "def dedupe(items):\n    return sorted(set(items))\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from dedupe import dedupe\n"
        "src = [3, 1, 3, 2, 1]\n"
        "out = dedupe(src)\n"
        "assert out == [3, 1, 2]\nassert src == [3, 1, 3, 2, 1]\nassert dedupe([]) == []",
    ),
)

TASK_FIX_CLASS_ATTR = BenchmarkTask(
    id="fix_class_attribute",
    description="计数器写成了共享类属性",
    prompt="counter2.py 的 Counter 把 count 放在了类属性上，所有实例共享计数。请修复为每个实例独立计数从 0 开始。",
    tags=["bugfix", "class"],
    setup=lambda tmp: write_files(tmp, {"counter2.py": "class Counter:\n    count = 0\n\n    def increment(self):\n        Counter.count += 1\n        return self.count\n"}),
    solved={"counter2.py": "class Counter:\n    def __init__(self):\n        self.count = 0\n\n    def increment(self):\n        self.count += 1\n        return self.count\n"},
    bad_samples=[{"counter2.py": "class Counter:\n    def __init__(self):\n        self.count = 10\n\n    def increment(self):\n        self.count += 1\n        return self.count\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from counter2 import Counter\n"
        "a = Counter(); b = Counter()\n"
        "assert a.increment() == 1\nassert b.increment() == 1  # b 不受 a 影响\nassert a.increment() == 2",
    ),
)

TASK_FIX_STRIP = BenchmarkTask(
    id="fix_strip",
    description="strip 的字符集参数用错",
    prompt="clean.py 的 clean 想去掉两端的 '0' 字符和空白，但实现有误（clean('00ab0') 应为 'ab'，clean('  x ') 应为 'x'）。请修复。",
    tags=["bugfix", "string"],
    setup=lambda tmp: write_files(tmp, {"clean.py": "def clean(s):\n    return s.strip(' ')\n"}),
    solved={"clean.py": "def clean(s):\n    return s.strip(' 0')\n"},
    bad_samples=[{"clean.py": "def clean(s):\n    return s.strip('0')\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from clean import clean\n"
        "assert clean('00ab0') == 'ab'\nassert clean('  x ') == 'x'\nassert clean('0 0y 0') == 'y'",
    ),
)

TASK_FIX_MAX_MIN = BenchmarkTask(
    id="fix_max_min",
    description="最高/最低分取值用反",
    prompt="scores.py 的 best 和 worst 把 max/min 用反了。请修复：best 返回最高分，worst 返回最低分。",
    tags=["bugfix", "builtin"],
    setup=lambda tmp: write_files(tmp, {"scores.py": "def best(scores):\n    return min(scores)\n\n\ndef worst(scores):\n    return max(scores)\n"}),
    solved={"scores.py": "def best(scores):\n    return max(scores)\n\n\ndef worst(scores):\n    return min(scores)\n"},
    bad_samples=[{"scores.py": "def best(scores):\n    return sorted(scores)[-2]\n\n\ndef worst(scores):\n    return min(scores)\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from scores import best, worst\n"
        "data = [70, 95, 60]\nassert best(data) == 95\nassert worst(data) == 60",
    ),
)

TASK_REVERSE_RANGE = BenchmarkTask(
    id="countdown_range",
    description="倒计时序列生成方向错误",
    prompt="seq.py 的 countdown(n) 应返回 [n, n-1, ..., 1]，现在返回的是升序。请修复（countdown(3) == [3, 2, 1]，countdown(1) == [1]）。",
    tags=["bugfix", "range"],
    setup=lambda tmp: write_files(tmp, {"seq.py": "def countdown(n):\n    return list(range(1, n + 1))\n"}),
    solved={"seq.py": "def countdown(n):\n    return list(range(n, 0, -1))\n"},
    bad_samples=[{"seq.py": "def countdown(n):\n    return list(range(n - 1, 0, -1))\n"}],
    validate=lambda tmp: _run_py(
        tmp,
        "from seq import countdown\nassert countdown(3) == [3, 2, 1]\nassert countdown(1) == [1]",
    ),
)


#: The original 20, in their published order.
ORIGINAL_TASKS: list[BenchmarkTask] = [
    TASK_FIX_IMPORT,
    TASK_ADD_VALIDATION,
    TASK_RENAME_SYMBOL,
    TASK_FIX_OFF_BY_ONE,
    TASK_WRITE_MODULE,
    TASK_FIX_LOOP_BOUND,
    TASK_FIX_STRING_CONCAT,
    TASK_FIX_EXCEPTION_TYPE,
    TASK_FIX_MUTABLE_DEFAULT,
    TASK_FIX_DICT_GET,
    TASK_FIX_SLICE,
    TASK_FIX_CONDITIONAL,
    TASK_ADD_KEYWORD_ARG,
    TASK_FIX_FSTRING,
    TASK_FIX_MISSING_RETURN,
    TASK_DEDUPE_LIST,
    TASK_FIX_CLASS_ATTR,
    TASK_FIX_STRIP,
    TASK_FIX_MAX_MIN,
    TASK_REVERSE_RANGE,
]

from . import tasks_hard, tasks_real, tasks_w6  # noqa: E402  (after the task type: they build on it)

#: Everything the benchmark knows: the original 20, the 12 of W6, the 8 hard ones.
ALL_TASKS: list[BenchmarkTask] = ORIGINAL_TASKS + tasks_w6.TASKS + tasks_hard.TASKS


def tasks_in(category: str) -> list[BenchmarkTask]:
    if category == tasks_real.CATEGORY:
        return list(tasks_real.tasks())
    return [t for t in ALL_TASKS if t.category == category]


def get_task(task_id: str) -> BenchmarkTask | None:
    if task_id in tasks_real._COMMITS:
        return next(t for t in tasks_real.tasks() if t.id == task_id)
    return next((t for t in ALL_TASKS if t.id == task_id), None)
