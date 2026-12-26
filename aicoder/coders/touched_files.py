"""Agent transaction boundary — what the agent touched, by category.

The precise-commit guarantee (auto_commit only ever commits these paths)
and every future consumer — diff summary, undo, checkpoint, session resume,
trace — read from the same ledger:

    created_files   did not exist before the agent wrote them
    modified_files  existed and the agent changed them
    deleted_files   the agent removed them (no delete tool yet; the
                    verification/recovery layers can record rollbacks here)

Change semantics (W1 / H02): tools report single-step :class:`FileEffect`
values; :meth:`TouchedFiles.apply_effects` is the only way effects enter the
ledger, and only real changes do — a failed, rejected or byte-identical
write leaves no trace.  Paths coming from effects are workspace-relative
posix paths, spelled identically in observations, events and checks.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..tools.result import FileEffect

_ACTIONS = ("created", "modified", "deleted")


@dataclass
class TouchedFiles:
    """Categorized record of files the agent touched (default: this session)."""

    created: set[str] = field(default_factory=set)
    modified: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)
    # Latest on-disk version (sha256) per relative path — binds verification
    # evidence to the exact content a check looked at.
    versions: dict[str, str] = field(default_factory=dict)
    # Tool calls that may have changed files with an unknown scope (shell).
    # ``apply_effects`` counts them here; the completion judge never reports
    # such a run as verified.
    unresolved: int = 0
    # Shell commands whose changes to the workspace git showed in full: they
    # are in the ledger as real effects.  What git cannot see was not checked;
    # the result says so.
    unseen: int = 0

    def record(self, path: str, action: str) -> None:
        """Record ``path`` under ``action`` in {created, modified, deleted}.

        Within one transaction ``created`` is sticky: a file the agent
        created and then edited again is still "created" (it is new in this
        transaction). Other categories overwrite each other.
        """
        if action not in _ACTIONS:
            raise ValueError(f"unknown touched action: {action!r}")
        if path in self.created:
            return
        target = getattr(self, action)
        target.add(path)
        for other in _ACTIONS:
            if other != action:
                getattr(self, other).discard(path)

    def apply_effects(self, effects) -> int:
        """Merge one tool call's effects into this run-level ledger.

        Returns the number of *new valid changes*: effects that moved a path
        to a version the ledger had not seen.  ``unchanged`` writes are not
        changes and are ignored; ``unknown`` only counts toward
        :attr:`unresolved`, ``unseen`` toward :attr:`unseen`.
        """
        new_changes = 0
        for raw in effects or ():
            effect = FileEffect.from_dict(raw)
            if effect.action == "unknown":
                self.unresolved += 1
            elif effect.action == "unseen":
                self.unseen += 1
            elif effect.is_change:
                if self.versions.get(effect.path) != effect.after:
                    new_changes += 1
                self.versions[effect.path] = effect.after
                self.record(effect.path, effect.action)
        return new_changes

    def record_created(self, path: str) -> None:
        self.record(path, "created")

    def record_modified(self, path: str) -> None:
        self.record(path, "modified")

    def record_deleted(self, path: str) -> None:
        self.record(path, "deleted")

    def all(self) -> list[str]:
        """Sorted union — the exact pathspec for a precise git commit."""
        return sorted(self.created | self.modified | self.deleted)

    def __len__(self) -> int:
        return len(self.created | self.modified | self.deleted)

    def __bool__(self) -> bool:
        return len(self) > 0

    def clear(self) -> None:
        self.created.clear()
        self.modified.clear()
        self.deleted.clear()
        self.versions.clear()
        self.unresolved = 0
        self.unseen = 0

    def restore(self, versions: dict[str, dict], unresolved: int = 0, unseen: int = 0) -> None:
        """Start from what an earlier attempt of the same task left on disk
        (W5 / H14): ``{path: {digest, action}}`` — only files that are still
        exactly as that attempt wrote them — and the unknown-scope and
        unseen marks it had.  Nothing is read or written here; the recovery verified the
        digests before calling this."""
        self.clear()
        for path, entry in versions.items():
            self.versions[path] = str(entry.get("digest", "") or "")
            self.record(path, str(entry.get("action", "modified") or "modified"))
        self.unresolved = int(unresolved or 0)
        self.unseen = int(unseen or 0)

    def snapshot(self) -> dict:
        """Serializable form for trace / session persistence."""
        return {
            "created": sorted(self.created),
            "modified": sorted(self.modified),
            "deleted": sorted(self.deleted),
            "versions": dict(sorted(self.versions.items())),
            "unresolved": self.unresolved,
            "unseen": self.unseen,
        }

    def summary(self) -> str:
        parts = []
        if self.created:
            parts.append(f"{len(self.created)} created")
        if self.modified:
            parts.append(f"{len(self.modified)} modified")
        if self.deleted:
            parts.append(f"{len(self.deleted)} deleted")
        if self.unresolved:
            parts.append(f"{self.unresolved} unknown-scope (shell)")
        return ", ".join(parts) if parts else "no files touched"
