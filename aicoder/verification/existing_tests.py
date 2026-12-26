"""Were tests that existed before the run altered by it?

A check that passes says something about the change only while the check
itself is still the one the user had.  A run that rewrites a failing
assertion passes too, so the judge is told which existing test files no
longer hold everything they held before.

Adding tests is not altering them.  A file is therefore recorded as its
*parts* — one per test, helper, import — and it is altered when a part is
gone or different, or when an added one can change what the old ones do
(a skip mark, a fixture used automatically, a name redefined).  Where the
parts cannot be told, any difference counts.

Known limits: a new test helper that patches the product at import time, or
a new fixture that overrides one of a ``conftest.py``, is not recognised.
"""
from __future__ import annotations

import ast
import hashlib
import os
import re
from collections import Counter

from ..tools.result import file_digest
from ..workspace.baseline import CATEGORIES, _git

#: Task id of the record a run keeps of the test files it edits.
KEPT_TESTS = "existing_tests"

_TEST_DIRS = {"tests", "test", "__tests__"}
_TEST_NAME = re.compile(
    r"^(test_.*|.*_test|conftest)\.py$|^.*\.(test|spec)\.[cm]?[jt]sx?$|^.*_test\.go$", re.IGNORECASE)
_PROSE = (".md", ".markdown", ".rst")

#: Names that act on the tests around them.
_PY_HOOKS = {
    "pytestmark", "__test__", "collect_ignore", "collect_ignore_glob", "load_tests",
    "setup_module", "teardown_module", "setup_function", "teardown_function",
    "setup_class", "teardown_class", "setup_method", "teardown_method",
    "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule",
    "asyncSetUp", "asyncTearDown", "__getattr__", "__getattribute__", "__init__", "__new__", "run",
}
_JAVA_HOOKS = re.compile(r"@(Before|After|Disabled|Ignore|TestInstance|ExtendWith|Rule|ClassRule)|^(static\s*)?\{")
_JS_HOOKS = re.compile(r"\b(skip|only|todo|xit|xtest|xdescribe|mock|beforeEach|beforeAll|afterEach|afterAll)\b")


def is_test_file(path: str) -> bool:
    """A test, or something in a test directory that tests read."""
    parts = path.replace("\\", "/").split("/")
    if _TEST_NAME.match(parts[-1]):
        return True
    return bool(_TEST_DIRS & {p.lower() for p in parts[:-1]}) and not parts[-1].lower().endswith(_PROSE)


# -- the record of one file ---------------------------------------------------


def snapshot(path: str, data: bytes) -> dict:
    """What is kept of a test file: digests and names, never its content."""
    text = data.decode("utf-8", "surrogateescape").removeprefix("\ufeff").replace("\r\n", "\n")
    record = {"text": _hash(text), "parts": None, "uses": []}
    name = path.lower()
    if name.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return record
        record["parts"] = _python_parts(tree.body, "")
        record["uses"] = sorted(
            {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            | {n.arg for n in ast.walk(tree) if isinstance(n, ast.arg)})
    elif name.endswith(".java"):
        record["parts"] = _java_parts(text)
    elif re.search(r"\.[cm]?[jt]sx?$", name):
        record["parts"] = [["", _hash(line.strip()), bool(_JS_HOOKS.search(line))]
                           for line in text.split("\n") if line.strip()]
        record["ordered"] = True  # lines mean nothing out of their order
    return record


def altered(before: dict, after: dict) -> bool:
    """Is anything of *before* gone, or no longer what it was, in *after*?"""
    if before["text"] == after["text"]:
        return False
    if before["parts"] is None or after["parts"] is None:
        return True
    old = [tuple(p) for p in before["parts"]]
    new = [tuple(p) for p in after["parts"]]
    if before.get("ordered"):
        rest = iter(new)
        if not all(part in rest for part in old):
            return True
    if Counter(old) - Counter(new):
        return True
    taken = {name for name, _digest, _acts in old if name}
    # what an old test looks up in its module: a new definition answers instead
    used = set(before["uses"])
    for name, _digest, acts in (Counter(new) - Counter(old)).elements():
        owner = name.rpartition(".")[0]
        if owner and owner not in taken:
            continue  # inside a class that is new itself
        if acts or name in taken or name in used:
            return True
    return False


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _python_parts(body: list[ast.stmt], prefix: str) -> list[list]:
    """``[name, digest, acts on others]`` of each statement; classes are
    entered, so a test added to one leaves the others as they were."""
    parts: list[list] = []

    def add(name: str, node_text: str, acts: bool = False) -> None:
        parts.append([prefix + name if name else "", _hash(node_text), acts or name in _PY_HOOKS])

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            marks = " ".join(ast.dump(d) for d in node.decorator_list)
            add(node.name, ast.dump(node), "autouse" in marks or node.name.startswith("pytest_"))
        elif isinstance(node, ast.ClassDef):
            head = [ast.dump(n) for n in (*node.decorator_list, *node.bases, *node.keywords)]
            add(node.name, f"class {node.name} {head}")
            parts += _python_parts(node.body, f"{prefix}{node.name}.")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            source = f"{'.' * node.level}{node.module or ''}" if isinstance(node, ast.ImportFrom) else ""
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                # `import a.b` next to `import a.c` binds the same `a`
                same = isinstance(node, ast.Import) and not alias.asname and "." in alias.name
                add("" if same else bound, f"import {source} {alias.name} {bound}", bound == "*")
        elif isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) for t in node.targets):
            for target in node.targets:
                add(target.id, ast.dump(node))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            add(node.target.id, ast.dump(node))
        elif isinstance(node, ast.Pass) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            continue  # a docstring, `...`
        else:
            add("", ast.dump(node), True)
    return parts


_JAVA_TOKEN = re.compile(
    r'//[^\n]*|/\*.*?\*/|"""(?:\\.|.)*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|[{};]|[^{};/"\']+|.', re.DOTALL)


def _java_parts(text: str) -> list[list]:
    """The members of the top-level types, and what stands outside them."""
    parts: list[list] = []
    depth, piece = 0, ""

    def close() -> None:
        nonlocal piece
        # white space is layout, except inside a literal
        plain = " ".join(piece.split())
        if plain:
            parts.append(["", _hash(plain), bool(_JAVA_HOOKS.search(plain))])
        piece = ""

    for token in _JAVA_TOKEN.findall(text):
        if token.startswith(("//", "/*")):
            continue
        if token == "}":
            depth -= 1
            if depth == 0:  # the end of a type
                close()
                continue
        piece += repr(token) if token[0] in "\"'" else token
        if token == "{":
            depth += 1
            if depth == 1:  # the head of a type
                close()
        elif (token == ";" and depth <= 1) or (token == "}" and depth == 1):
            close()
    close()
    return parts


# -- the files of one run -----------------------------------------------------


def altered_tests(root: str, changed: list[str], baseline: dict | None, kept: dict[str, dict]) -> list[str]:
    """Those of *changed* that are existing test files the run altered.

    *baseline* is the workspace record of the run's start, *kept* the
    snapshots taken before a first edit (with the digest they were taken of).
    """
    out = []
    for path in sorted(p for p in changed if is_test_file(p)):
        now = _read(os.path.join(root, path))
        existed, before = _original(root, path, baseline or {}, kept.get(path))
        if not existed:
            continue
        if now is None or before is None or altered(before, snapshot(path, now)):
            if before is None and now is not None and file_digest(os.path.join(root, path)) == _start(path, baseline):
                continue  # the version that cannot be read back is the one still there
            out.append(path)
    return out


def _original(root: str, path: str, baseline: dict, kept: dict | None) -> tuple[bool, dict | None]:
    """(did the file exist when the run started, what it held — None: unknown).

    Git is asked first: a snapshot is taken at the first *edit*, and a shell
    command may have been at the file before that.
    """
    start = _start(path, baseline)
    if start is not None:  # the user had uncommitted changes in it
        if not start:
            return False, None
        return True, kept if kept and kept.get("digest") == start else None
    if baseline.get("git") and baseline.get("head"):
        blob = _git(root, "cat-file", "blob", f"{baseline['head']}:./{path}")
        if blob is not None:
            return True, snapshot(path, blob)
    return (True, kept) if kept else (False, None)


def _start(path: str, baseline: dict | None) -> str | None:
    """Digest of an uncommitted file at the start ("" = deleted), None: not one."""
    for name in CATEGORIES:
        entry = ((baseline or {}).get(name) or {}).get(path)
        if entry is not None:
            return str(entry.get("worktree", "") or "")
    return None


def _read(full: str) -> bytes | None:
    try:
        with open(full, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def take_snapshot(root: str, path: str) -> dict | None:
    """The record of an existing test file, before the run's first edit."""
    full = os.path.join(root, path)
    data = _read(full) if is_test_file(path) else None
    return None if data is None else {**snapshot(path, data), "digest": file_digest(full) or ""}
