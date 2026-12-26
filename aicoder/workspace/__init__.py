"""Workspace — what the agent may change, and what was there before it did.

  ``baseline``  the uncommitted state of a workspace at one moment:
                staged, unstaged and untracked paths with digests (W5 / H13),
                and the visible effect of a shell command between two scans
"""

from .baseline import (
    MAX_ENTRIES,
    FileVersion,
    WorkspaceBaseline,
    attributable,
    capture,
    delta,
    index_changes,
    recapture,
    shell_effects,
    accounted_for,
)

__all__ = [
    "MAX_ENTRIES", "FileVersion", "WorkspaceBaseline", "attributable", "capture", "delta",
    "index_changes", "recapture", "shell_effects", "accounted_for",
]
