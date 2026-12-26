"""Workspace baseline — what the workspace looked like before a run changed it (W5 / H13).

A run starts by recording the three kinds of uncommitted change git knows
about, each with digests and never with content:

    staged     in the index, different from HEAD
    unstaged   in the working tree, different from the index
    untracked  not known to git at all

That one record answers, at any later time, the question a recovery has to
ask: *is this difference the user's own work, or did the run produce it?*
Nothing here writes, stages or resets anything — the module only reads.

The same scan, taken before and after a shell command the policy allowed to
run, is the command's visible effect on the workspace (:func:`shell_effects`).
What git cannot see (ignored files, writes outside the workspace, anything
that is not a file) is not claimed: :func:`attributable` says when a visible
diff is the whole effect of a command, :func:`accounted_for` when it is at
least everything the command did to the files git watches.  Where neither
holds the caller keeps the "scope unknown" marker.

``git`` is invoked as a subprocess with ``-C <root>``; no repository, or a
git that fails, gives ``git=False`` and an empty record rather than an error.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Iterable

from ..tools.result import FileEffect, file_digest

#: Entries kept per category.  A workspace with more uncommitted files than
#: this still gets a record, flagged ``truncated``.
MAX_ENTRIES = 200

#: The agent's own state directory — written all through a run, never part
#: of what the run did to the workspace.
STATE_DIR = ".aicoder"

CATEGORIES = ("staged", "unstaged", "untracked")


@dataclass
class FileVersion:
    """Digests of one path in the three places git keeps it ("" = absent)."""

    worktree: str = ""  # sha256 of the working file
    index: str = ""     # sha256 of the blob in the index
    head: str = ""      # sha256 of the blob at HEAD

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "FileVersion":
        d = data or {}
        return cls(**{name: str(d.get(name, "") or "") for name in ("worktree", "index", "head")})


@dataclass
class WorkspaceBaseline:
    """The uncommitted state of one workspace at one moment."""

    head: str = ""  # commit sha ("" when there are no commits)
    git: bool = False
    staged: dict[str, FileVersion] = field(default_factory=dict)
    unstaged: dict[str, FileVersion] = field(default_factory=dict)
    untracked: dict[str, FileVersion] = field(default_factory=dict)
    # Paths that were clean (or absent) when asked about — the files a run
    # already changed, so a later scan still sees them.
    others: dict[str, FileVersion] = field(default_factory=dict)
    truncated: bool = False  # too many entries, or git failed to list them

    # -- serialisation -------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "head": self.head, "git": self.git, "truncated": self.truncated,
            **{name: {p: v.to_dict() for p, v in getattr(self, name).items()} for name in CATEGORIES},
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "WorkspaceBaseline":
        d = data or {}
        return cls(
            head=str(d.get("head", "") or ""), git=bool(d.get("git", False)),
            truncated=bool(d.get("truncated", False)),
            **{name: {p: FileVersion.from_dict(v) for p, v in (d.get(name) or {}).items()} for name in CATEGORIES},
        )

    # -- views ---------------------------------------------------------------
    def files(self) -> dict[str, tuple[str, FileVersion]]:
        """Every path of the record with its category (a path can be staged
        AND edited afterwards: staged wins, it is the more specific state)."""
        out: dict[str, tuple[str, FileVersion]] = {}
        for name in reversed(CATEGORIES):  # untracked, unstaged, staged — earlier names win
            for path, version in getattr(self, name).items():
                out[path] = (name, version)
        for path, version in self.others.items():
            out.setdefault(path, ("clean", version))
        return out

    def dirty_paths(self) -> list[str]:
        """Staged, unstaged and untracked paths — the user's own work."""
        return sorted({path for name in CATEGORIES for path in getattr(self, name)})

    def changed_paths(self) -> list[str]:
        """Everything a later scan must look at again."""
        return sorted(self.files())


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------


def _git(root: str, *args: str, stdin: bytes | None = None) -> bytes | None:
    # The child gets a stdin of its own: inheriting the backend's (a pipe
    # with a read pending on it in --serve mode) makes it hang on Windows.
    feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        proc = subprocess.run(
            ["git", "-C", root, *args], capture_output=True, timeout=60, **feed,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _text(raw: bytes | None) -> str:
    return raw.decode("utf-8", "replace").strip() if raw else ""


def _paths(raw: bytes | None) -> list[str]:
    """``-z`` output: NUL-separated, unquoted paths relative to the repo root."""
    if not raw:
        return []
    return sorted({os.fsdecode(p).replace("\\", "/") for p in raw.split(b"\0") if p})


def _state_path(posix: str) -> bool:
    return posix == STATE_DIR or posix.startswith(STATE_DIR + "/") or f"/{STATE_DIR}/" in posix


def _blobs(root: str, requests: list[str]) -> list[bytes | None]:
    """Blob bytes for ``git cat-file --batch`` requests, in order (None = missing)."""
    if not requests:
        return []
    stdin = "".join(f"{os.fsencode(r).decode('utf-8', 'surrogateescape')}\n" for r in requests).encode(
        "utf-8", "surrogateescape")
    out = _git(root, "cat-file", "--batch", stdin=stdin)
    if out is None:
        return [None] * len(requests)
    blobs, pos = [], 0
    for _ in requests:
        end = out.find(b"\n", pos)
        if end < 0:
            return blobs + [None] * (len(requests) - len(blobs))
        header = out[pos:end].decode("utf-8", "replace").split()
        pos = end + 1
        if len(header) == 3 and header[1] == "blob":
            size = int(header[2])
            blobs.append(out[pos:pos + size])
            pos += size + 1  # the newline after the content
        else:  # "<object> missing"
            blobs.append(None)
    return blobs


def _digest(data: bytes | None) -> str:
    from ..tools.result import digest_bytes

    return digest_bytes(data) if data is not None else ""


class _Layout:
    """Paths git reports are relative to the repository root; the ledger
    spells them relative to the workspace root.  Usually the same place."""

    def __init__(self, root: str, top: str) -> None:
        self.root, self.top = os.path.abspath(root), os.path.abspath(top)
        self.same = os.path.normcase(self.root) == os.path.normcase(self.top)

    def to_git(self, rel: str) -> str:
        if self.same or not rel:
            return rel
        return os.path.relpath(os.path.join(self.root, *rel.split("/")), self.top).replace("\\", "/")

    def to_rel(self, git_path: str) -> str:
        if self.same:
            return git_path
        rel = os.path.relpath(os.path.join(self.top, *git_path.split("/")), self.root).replace("\\", "/")
        return rel if rel != ".." and not rel.startswith("../") else ""


def capture(root: str, extra: Iterable[str] = ()) -> WorkspaceBaseline:
    """The uncommitted state of *root*, plus the paths in *extra* that are
    clean (files a run already changed, so a later scan still sees them).
    Digests only; the working tree, the index and HEAD are not touched."""
    root = os.path.abspath(root)
    extra = [p for p in dict.fromkeys(extra) if p and not _state_path(p.replace("\\", "/"))]
    top_raw = _git(root, "rev-parse", "--show-toplevel")
    if not top_raw:
        clean = WorkspaceBaseline(git=False)
        clean.others = {p: FileVersion(worktree=_disk(root, p)) for p in extra}
        return clean
    layout = _Layout(root, os.fsdecode(top_raw.strip()))
    baseline = WorkspaceBaseline(head=_text(_git(root, "rev-parse", "--verify", "HEAD")), git=True)
    raw_lists = {
        "staged": _git(root, "diff", "--cached", "--name-only", "-z"),
        "unstaged": _git(root, "diff", "--name-only", "-z"),
        "untracked": _git(root, "ls-files", "--others", "--exclude-standard", "-z"),
    }
    listed = {name: _paths(raw) for name, raw in raw_lists.items()}
    git_paths: dict[str, str] = {}  # workspace-relative -> git-relative
    # a list git failed to give is not an empty one
    baseline.truncated = any(raw is None for raw in raw_lists.values())
    versions: dict[str, FileVersion] = {}  # one record per path, whatever it is in
    for name in CATEGORIES:
        target = getattr(baseline, name)
        for git_path in listed[name]:
            if _state_path(git_path):
                continue  # the agent's own event log is not the user's work
            rel = layout.to_rel(git_path)
            if not rel or rel in target:
                continue
            if len(target) >= MAX_ENTRIES:
                baseline.truncated = True
                break
            if rel not in versions:
                git_paths[rel] = git_path
                versions[rel] = FileVersion()
            target[rel] = versions[rel]
    for rel in extra:
        if rel not in versions:
            git_paths[rel] = layout.to_git(rel)
            versions[rel] = FileVersion()
        if not any(rel in getattr(baseline, name) for name in CATEGORIES):
            baseline.others[rel] = versions[rel]
    order = list(versions)
    index_of = _blobs(root, [f":{git_paths[r]}" for r in order])
    head_of = _blobs(root, [f"HEAD:{git_paths[r]}" for r in order])
    for i, rel in enumerate(order):
        version = versions[rel]
        version.worktree = _disk(root, rel)
        version.index = _digest(index_of[i])
        version.head = _digest(head_of[i])
    return baseline


def _disk(root: str, rel: str) -> str:
    return file_digest(os.path.join(root, *rel.split("/"))) or ""


def recapture(root: str, before: WorkspaceBaseline) -> WorkspaceBaseline:
    """The same scan again, still looking at every path *before* knew."""
    return capture(root, before.changed_paths())


# ---------------------------------------------------------------------------
# differences
# ---------------------------------------------------------------------------


def _view(baseline: WorkspaceBaseline, path: str) -> dict | None:
    found = baseline.files().get(path)
    if found is None:
        return None
    name, version = found
    return {"category": name, **version.to_dict()}


def delta(before: WorkspaceBaseline, after: WorkspaceBaseline) -> list[dict]:
    """Every path whose category or any digest differs between two scans, in
    path order: ``{path, was, now}`` (a side that did not know the path is
    ``None``).  Index-only changes (a ``git add``) appear here too."""
    out = []
    for path in sorted(set(before.files()) | set(after.files())):
        was, now = _view(before, path), _view(after, path)
        if was is None or now is None:
            out.append({"path": path, "was": was, "now": now})
            continue
        if was["category"] != now["category"] or any(was[k] != now[k] for k in ("worktree", "index", "head")):
            out.append({"path": path, "was": was, "now": now})
    return out


#: Directories Python tools fill as they run: running the code writes them,
#: nobody changed the code.
_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _is_cache(path: str) -> bool:
    return not _CACHE_DIRS.isdisjoint(path.replace("\\", "/").split("/"))


def shell_effects(before: WorkspaceBaseline, after: WorkspaceBaseline, tool: str = "run_shell") -> list[FileEffect]:
    """What a shell command visibly changed, as ledger effects: the working
    file of every path whose bytes differ between the two scans.  Paths git
    does not show are not claimed — that is what ``attributable`` is for.
    Caches are left out: they are no change to check or to commit."""
    effects: list[FileEffect] = []
    for change in delta(before, after):
        if _is_cache(change["path"]):
            continue
        was, now = change["was"] or {}, change["now"] or {}
        old, new = was.get("worktree", ""), now.get("worktree", "")
        if old == new:
            continue  # staged or reverted, same bytes
        if not old:
            action = "created"
        elif not new:
            action = "deleted"
        else:
            action = "modified"
        effects.append(FileEffect(action=action, path=change["path"], before=old, after=new, tool=tool))
    return effects


def accounted_for(before: WorkspaceBaseline, after: WorkspaceBaseline) -> bool:
    """True when :func:`shell_effects` holds everything a command did to the
    files git watches, each with a version a check can be bound to.

    Not so when a scan is incomplete, when HEAD moved (a commit, another
    branch), or when a changed path has no content to look at: a deleted file,
    or a directory git does not look into (a nested repository, a submodule).
    """
    if not (before.git and after.git) or before.truncated or after.truncated or before.head != after.head:
        return False
    for change in delta(before, after):
        if _is_cache(change["path"]):
            continue
        was, now = change["was"], change["now"] or {}
        if not now.get("worktree") and (was is None or was.get("worktree")):
            return False
    return True


#: Commands whose whole effect IS a change to workspace files: the policy's
#: "routine creation" tier.  Everything else may do more than git can see.
_FILE_ONLY_COMMANDS = frozenset({"mkdir", "touch"})


def attributable(command: str, level, root: str | None) -> bool:
    """True when the visible diff of *command* is all it did to the workspace:
    a simple ``mkdir`` / ``touch`` (no operator, no substitution) whose every
    path argument resolves inside *root*.  ``level`` is the policy's verdict
    (``shell_policy.RiskLevel``)."""
    from ..shell_policy import RiskLevel, is_simple_command

    if level is not RiskLevel.LOW or not is_simple_command(command or ""):
        return False
    from ..security.workspace import is_inside_workspace

    tokens = command.split()
    paths = [t for t in tokens[1:] if not t.startswith("-")]
    return all(is_inside_workspace(root, t) for t in paths) if paths else True


def index_changes(before: WorkspaceBaseline, after: WorkspaceBaseline) -> list[dict]:
    """Paths whose staged content changed between two scans.  A path the
    first scan did not list was clean, i.e. staged as committed: its index
    content was its HEAD content."""
    out = []
    for change in delta(before, after):
        was, now = change["was"] or {}, change["now"] or {}
        was_index = was.get("index", "") if was else now.get("head", "")
        if was_index != now.get("index", ""):
            out.append({"path": change["path"], "was": was_index, "now": now.get("index", "")})
    return out
