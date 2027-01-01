"""Project boundaries — which sub-project a changed file belongs to (W3 / H07).

A workspace can hold several projects side by side.  This repository, for
one, has a Python project at its root (``pyproject.toml``) and a TypeScript
project in ``aicoder-tui/`` (``package.json``, ``tsconfig.json``); the W3
sample adds a Maven project under ``examples/order-service/``.  A check has
to run in the project that owns the changed file, with that project's own
tooling: editing a ``.tsx`` says nothing about the Python package, and a
Python edit must not start a TypeScript typecheck.

    find_project()      the nearest project root above a file, never above
                        the workspace root
    group_changes()     changed files -> per-project lists, plus the files
                        that could not be placed and why
    DEFAULT_REQUIRED_CHECKS
                        the checks a project of each kind must pass when the
                        task does not declare any

One table drives both the planner and the policy: ``SUFFIX_KIND`` says what
a file is, and everything downstream — what triggers verification, which
project it belongs to, which checks apply to it — reads from it.

Supported: Python, the current TUI (TypeScript / JavaScript in a Node
project) and single-module Maven.  Gradle, multi-module Maven and custom
repository scripts are out of scope.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

PYTHON, NODE, MAVEN = "python", "node", "maven"

#: suffix -> project kind.  Lower-case; the single source for "what is this file".
SUFFIX_KIND: dict[str, str] = {
    ".py": PYTHON,
    ".java": MAVEN,
    **{suffix: NODE for suffix in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")},
}

#: Suffixes that trigger verification (see :func:`triggers_verification`).
TRIGGER_SUFFIXES: tuple[str, ...] = tuple(SUFFIX_KIND)

#: The files that mark a project root, per kind, in order of precedence within
#: one directory.  The search stops at the workspace root, inclusive.
MARKERS: dict[str, tuple[str, ...]] = {
    PYTHON: ("pyproject.toml",),
    NODE: ("package.json", "tsconfig.json"),
    MAVEN: ("pom.xml",),
}
_MARKER_KIND: dict[str, str] = {
    marker: kind for kind, markers in MARKERS.items() for marker in markers
}

#: What a Maven build puts on the classpath, whatever its type: ``mvn test``
#: runs with it, so that is its check (``application.yml``, a template, a
#: message bundle).  A file whose name already says its kind keeps that kind.
_MAVEN_RESOURCE = re.compile(r"(^|/)src/(main|test)/resources/")

#: The checks a project of each kind must pass when the task declares none.
#: Every one of them speaks only about its own kind's files (see
#: ``check_applies`` in harness/completion.py), so the defaults can simply be
#: the union: a Python edit needs its syntax check, a ``.tsx`` edit its
#: typecheck, a Java edit the module's tests — and nothing else.
DEFAULT_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    PYTHON: ("syntax_check",),
    NODE: ("type_check",),
    MAVEN: ("project_tests",),
}
ALL_DEFAULT_REQUIRED_CHECKS: tuple[str, ...] = tuple(
    check for checks in DEFAULT_REQUIRED_CHECKS.values() for check in checks
)

#: Checks that run a test suite.  A failure in one of these is the only kind
#: that can be "already failing before the run", so these are the checks a
#: baseline is taken for.
TEST_CHECKS: frozenset[str] = frozenset({"test_subset", "project_tests"})

#: Which changed files a built-in check speaks about; a declared check we
#: know nothing narrower about covers every changed file.  This is why the
#: defaults can simply be the union of the kinds' needs, and why mypy — which
#: shares the ``type_check`` id — is never a required check of a Python file.
CHECK_APPLIES_TO: dict[str, Callable[[str], bool]] = {
    "syntax_check": lambda path: path.endswith(".py"),
    "type_check": lambda path: kind_of(path) == NODE,
    "project_tests": lambda path: kind_of(path) == MAVEN,
    "test_subset": lambda path: path.endswith(".py"),
}


def check_applies(check_id: str, path: str) -> bool:
    """Does the check *check_id* say anything about the file *path*?"""
    predicate = CHECK_APPLIES_TO.get(check_id)
    return bool(predicate(path)) if predicate else True


def kind_of(path: str) -> str:
    """Project kind of *path* by its name, else by its place in a Maven
    source tree — ``""`` for files we know no check for."""
    path = path.replace("\\", "/")
    name = path.rsplit("/", 1)[-1]
    kind = _MARKER_KIND.get(name) or SUFFIX_KIND.get(os.path.splitext(name)[1].lower(), "")
    return kind or (MAVEN if _MAVEN_RESOURCE.search(path) else "")


def triggers_verification(path: str, patterns: Collection[str]) -> bool:
    """Does a change to *path* start verification under the suffix *patterns*?

    The build file and the resources of a Maven project have no suffix of
    their own; they trigger wherever ``.java`` does."""
    return path.endswith(tuple(patterns)) or (".java" in patterns and kind_of(path) == MAVEN)


#: Prose: there is nothing in it a check could verify.
_DOCUMENT_SUFFIXES = (".md", ".markdown", ".rst", ".txt")
#: ``.txt`` files that a build reads.
_BUILD_TEXT = re.compile(r"(^|/)(requirements[^/]*/[^/]+|(requirements|constraints)[^/]*|cmakelists)\.txt$")


def is_document(path: str) -> bool:
    """A change to *path* is done without a check; any other file that no
    check speaks about — code, configuration, an unknown type — is not."""
    name = path.replace("\\", "/").lower()
    return name.endswith(_DOCUMENT_SUFFIXES) and not _BUILD_TEXT.search(name)


def is_code(path: str) -> bool:
    return bool(kind_of(path))


@dataclass(frozen=True)
class ProjectRef:
    """One sub-project of the workspace.

    ``rel`` is the project directory relative to the workspace root, posix,
    ``""`` when the project IS the workspace root; ``id`` is its stable key in
    events and run state.  An implicit Python project (``marker == ""``) is the
    workspace root without a ``pyproject.toml`` — Python still gets its syntax
    check there, it needs no manifest.
    """

    kind: str
    root: str
    rel: str
    marker: str

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.rel or '.'}"

    @property
    def label(self) -> str:
        return self.rel or "<workspace root>"

    def to_dict(self) -> dict:
        return {"kind": self.kind, "root": self.rel or ".", "marker": self.marker, "id": self.id}


@dataclass
class ChangeGroups:
    """Changed files, placed into their projects.

    ``projects`` is ordered by first appearance so plans and events are
    stable; ``unplaced`` lists the files no check can be planned for, with
    the reason: an unsupported file type, or a known type with no project
    marker anywhere between the file and the workspace root.
    """

    projects: list[tuple[ProjectRef, list[str]]]
    unplaced: list[dict]

    def files_of(self, project: ProjectRef) -> list[str]:
        for owner, files in self.projects:
            if owner == project:
                return files
        return []


def find_project(path: str, workspace_root: str) -> ProjectRef | None:
    """Nearest project owning *path* (workspace-relative posix), or None.

    The search starts in the file's directory and walks up to the workspace
    root and no further: a marker above the root belongs to another tree.
    """
    kind = kind_of(path)
    if not kind:
        return None
    try:
        root = Path(workspace_root).resolve()
        target = (root / path).resolve()
        directory = target if target.is_dir() else target.parent
        directory.relative_to(root)
    except (OSError, ValueError):
        return None
    while True:
        for marker in MARKERS[kind]:
            if (directory / marker).is_file():
                rel = directory.relative_to(root).as_posix()
                return ProjectRef(kind, str(directory), "" if rel == "." else rel, marker)
        if directory == root:
            return None
        directory = directory.parent


def implicit_python(workspace_root: str) -> ProjectRef:
    """The workspace root as a Python project without a manifest."""
    return ProjectRef(PYTHON, str(Path(workspace_root).resolve()), "", "")


def group_changes(changed_files, workspace_root: str) -> ChangeGroups:
    """Place every changed file in its project; same file twice counts once."""
    root = str(workspace_root)
    groups: dict[ProjectRef, list[str]] = {}
    unplaced: list[dict] = []
    seen: set[str] = set()
    for raw in changed_files:
        path = raw.replace("\\", "/")
        if path in seen:
            continue
        seen.add(path)
        project = find_project(path, root)
        kind = kind_of(path)
        if project is None and kind == PYTHON:
            project = implicit_python(root)
        if project is not None:
            groups.setdefault(project, []).append(path)
            continue
        if not kind:
            detail = f"no check is defined for {os.path.splitext(path)[1] or 'this kind of'} files"
        else:
            detail = f"no {' or '.join(MARKERS[kind])} found above {path} up to the workspace root"
        unplaced.append({
            "path": path,
            "reason": "unsupported_file" if not kind else "no_project",
            "detail": detail,
        })
    return ChangeGroups(list(groups.items()), unplaced)


# ---------------------------------------------------------------------------
# Tooling of each project kind — what the planned command starts with
# ---------------------------------------------------------------------------


#: Where a Node project keeps its own TypeScript compiler.  The check runs
#: that one, never ``npx`` (which may download a package), and never a
#: project script (a script is arbitrary repository code).
TSC = "node_modules/typescript/bin/tsc"


def maven_command(project_root: str) -> list[str]:
    """How the project's Maven is started — paths relative to the project.

    The project's own wrapper when it ships one: ``mvnw.cmd`` on Windows,
    ``mvnw`` elsewhere — handed to ``sh`` so it works even when the
    executable bit was lost on checkout.  Otherwise ``mvn`` from PATH.
    Whether any of them exists is the runner's preflight question.

    Maven and javac messages are pinned to English UTF-8 so failure text can
    be parsed the same way on every machine; surefire copies the session's
    user properties into the forked test JVM, so they apply there as well.
    """
    if os.name == "nt":
        if (Path(project_root) / "mvnw.cmd").is_file():
            return ["mvnw.cmd", *MAVEN_PINNED_OUTPUT]
    elif (Path(project_root) / "mvnw").is_file():
        return ["sh", "mvnw", *MAVEN_PINNED_OUTPUT]
    return ["mvn", *MAVEN_PINNED_OUTPUT]


MAVEN_PINNED_OUTPUT = ["-B", "-Duser.language=en", "-Duser.country=US", "-Dfile.encoding=UTF-8"]
