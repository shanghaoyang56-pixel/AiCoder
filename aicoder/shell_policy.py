"""Shell command policy — the single structured assessment entry point.

Replaces prefix-regex guessing: every run_shell decision flows through
``assess()`` and gets a structured :class:`CommandAssessment`. The auto-safe
list is deliberately tiny (v1 conservative — safety beats coverage):

  git status / git diff / git log   (+ flags known to only read; not --output)
  pwd
  ls / dir                          (+ flags; paths inside the workspace)
  cat <exactly one file inside the workspace>   (root required)
  python / python3 / node --version
  mkdir / touch <unprotected paths inside the workspace>
                                    (LOW — act-mode routine creation only)
  <current interpreter> -m py_compile <workspace files>
                                    (argv form only — parse-only, used by the
                                     verification runner; never a bare python)

Anything else requires user approval (act mode) or is denied outright
(read-only modes). Compound constructs never auto-execute:

  no shell operators     (;  &&  ||  |  &)
  no redirection         (>  >>  <)
  no command substitution (`...`  $(...))
  no multi-command lines (newline)

``assess_argv`` classifies a command that is already a list of arguments and
will run WITHOUT a shell (verification tasks): arguments are exact, so a
path containing spaces or ``;`` cannot change what runs.

BLOCKED_PATTERNS are absolute — no setting, approval, or mode ever executes
them. DANGEROUS_PATTERNS always force explicit confirmation.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from enum import Enum


class RiskLevel(str, Enum):
    """Ordered risk classification for a shell command."""

    SAFE = "safe"          # auto-executable single read-only command
    LOW = "low"            # auto-executable in act mode (mkdir/touch)
    MEDIUM = "medium"      # ordinary command — requires approval
    HIGH = "high"          # destructive-ish — always confirm
    CRITICAL = "critical"  # absolutely blocked — never executes


@dataclass(frozen=True)
class CommandAssessment:
    """Structured verdict for one shell command — the only contract consumers get."""

    level: RiskLevel = RiskLevel.MEDIUM
    reasons: list[str] = field(default_factory=list)
    requires_approval: bool = True
    blocked: bool = False

    @property
    def auto_safe(self) -> bool:
        return self.level is RiskLevel.SAFE


# Metacharacters that turn one command into a compound / redirecting /
# substituting one. Presence ANYWHERE disqualifies auto-execution. This is
# deliberately conservative — quoted metacharacters (grep "a|b") also count —
# because a false positive costs one approval prompt while a false negative
# costs arbitrary code execution.
SHELL_METACHARS: tuple[str, ...] = (
    ";", "&&", "||", "|", "&", "`", "$(", "\n", "\r", ">", "<",
)


def is_simple_command(command: str) -> bool:
    """True when the command has no chaining / redirect / substitution."""
    return not any(ch in command for ch in SHELL_METACHARS)


# ── Absolute prohibitions (never execute, cannot be overridden) ──
BLOCKED_PATTERNS: list[tuple[str, str]] = [
    (r'\brm\s+(-[a-zA-Z]*f[a-zA-Z]*\s+|/?)(/\s*$|/\s*>)',
     'BLOCKED: rm -rf on root path — irreversible disk destruction'),
    (r'\brm\s+-[a-zA-Z]*f[a-zA-Z]*\s+~[/\s]*$',
     'BLOCKED: rm -rf on home directory — irreversible data loss'),
    (r'\bdd\s+if=.*of=/dev/sd[a-z]',
     'BLOCKED: dd writing to raw disk device'),
    (r'>\s*/dev/sd[a-z]',
     'BLOCKED: writing to raw disk device'),
    (r'\bchmod\s+-R\s+777\s+/',
     'BLOCKED: chmod 777 on root — security hazard'),
    (r':\(\)\s*\{\s*:\|:&\s*\}\s*;',
     'BLOCKED: fork bomb detected'),
    (r'\bmkfs\b',
     'BLOCKED: filesystem format command'),
    (r'\b(fdisk|parted)\b',
     'BLOCKED: disk partitioning command'),
    (r'>\s*/dev/mem',
     'BLOCKED: writing to /dev/mem'),
    (r'\bsysctl\s+-w\s',
     'BLOCKED: runtime kernel parameter modification'),
]

# ── Destructive-but-overrideable (always force explicit confirmation) ──
# Union of the former approval.py and run_shell_handler.py lists.
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (r'\brm\s+-rf\s+/', 'DESTRUCTIVE: rm -rf on root'),
    (r'\brm\s+-rf\s+~', 'DESTRUCTIVE: rm -rf on home'),
    (r'\brm\s+-rf\s+\*', 'DESTRUCTIVE: recursive force delete'),
    (r'\brm\s+-[a-zA-Z]*f[a-zA-Z]*\s+', 'WARNING: rm with force flag'),
    (r'>\s*/dev/sd[a-z]', 'DESTRUCTIVE: raw disk write'),
    (r'\bdd\s+if=', 'DESTRUCTIVE: raw disk copy (dd)'),
    (r'\bchmod\s+-R\s+777\b', 'WARNING: recursive chmod 777'),
    (r'\bgit\s+push\s+--force\b.*\b(main|master)\b',
     'DESTRUCTIVE: force push to main/master'),
    (r'\bgit\s+reset\s+--hard\b',
     'DESTRUCTIVE: git reset --hard discards uncommitted changes'),
    (r'\bgit\s+clean\s+-[a-zA-Z]*f',
     'DESTRUCTIVE: git clean -f removes untracked files'),
    (r'\bkill\s+-9\s+1\b', 'WARNING: killing init process'),
    (r'\b(taskkill|pkill|killall)\s+.*-9\b',
     'WARNING: force killing processes'),
    (r'\bshutdown\b', 'WARNING: system shutdown command'),
    (r'\breboot\b', 'WARNING: system reboot command'),
    (r':\(\)\s*\{\s*:\|:&\s*\}\s*;', 'FORK BOMB detected'),
    (r'\bformat\s+[A-Z]:', 'DESTRUCTIVE: disk format'),
    (r'\bdel\s+/[fsq].*\\WINDOWS',
     'DESTRUCTIVE: Windows system file deletion'),
]

# ── v1 conservative auto-safe forms ──
_GIT_SAFE_SUBCOMMANDS = frozenset({"status", "diff", "log"})
# Flags of those subcommands that only read. An allowlist, because a denylist
# of ``--output`` cannot hold: git accepts abbreviations (``--outpu=f``) and the
# shell removes quotes and backslashes (``"--output=f"``) before git sees them.
_GIT_READ_FLAGS = frozenset("""
    -- -p -u -s -b -sb -v -vv -a -w -z -n -i -E -F -P -R -S -G -M -C -uno -unormal -uall
    --patch --no-patch --raw --stat --numstat --shortstat --dirstat --summary --compact-summary
    --name-only --name-status --cached --staged --merge-base --check --full-index --binary --text
    --minimal --patience --histogram --word-diff --color-words --color --no-color --no-prefix
    --no-ext-diff --no-textconv --no-renames --find-renames --find-copies --function-context
    --ignore-all-space --ignore-space-change --ignore-space-at-eol --ignore-blank-lines
    --exit-code --quiet --relative --pickaxe-all --pickaxe-regex
    --oneline --graph --decorate --no-decorate --all --branches --tags --remotes --merges
    --no-merges --first-parent --follow --reverse --date-order --topo-order --author-date-order
    --abbrev-commit --no-abbrev-commit --left-right --cherry-pick --cherry-mark
    --full-history --regexp-ignore-case --all-match --invert-grep
    --max-count --skip --since --until --after --before --author --committer --grep --date
    --short --branch --show-stash --long --verbose --porcelain --untracked-files --ignored
    --ahead-behind --no-ahead-behind --column --no-column
""".split())
# Of the flags above, or on their own, the ones written ``--flag=value``.
_GIT_READ_VALUE_FLAGS = frozenset("""
    --stat --dirstat --unified --word-diff --color --find-renames --find-copies --diff-filter
    --diff-algorithm --abbrev --relative --submodule --ignore-submodules --inter-hunk-context
    --max-count --skip --since --until --after --before --author --committer --grep --date
    --pretty --format --decorate --porcelain --untracked-files --ignored --column
""".split())
_GIT_FLAG_VALUE = re.compile(r"[\w.,:/@%+-]*")
_GIT_SHORT_VALUE = re.compile(r"-\d+|-[nU]\d+|-[MC]\d+%?|-[SG][\w.]+")
# A revision or path: starts with a character no shell turns into an option,
# and holds nothing (``$X``, ``%X%``, ``!X!``) that expands to further words.
_GIT_PLAIN_ARG = re.compile(r"[\w./:@][^$%!]*")
_VERSION_TOOLS = frozenset({"python", "python3", "node"})
_VERSION_FLAGS = frozenset({"--version", "-V", "-v"})
# Routine creation, with the flags that name no further file.
_ACT_ROUTINE_COMMANDS: dict[str, frozenset[str]] = {
    "mkdir": frozenset({"-p", "-v", "-pv", "-vp", "--parents", "--verbose"}),
    "touch": frozenset({"-a", "-c", "-m", "--no-create"}),
}
# A flag of ls / dir, holding nothing a shell expands. Not the ones that follow
# symlinks (``-L``, ``--dereference``): with ``-R`` those lead out of the tree.
_LIST_FLAG = re.compile(r"-[A-KM-Za-z0-9]+|--(?!de)[a-z][a-z-]*(=[\w.:+-]*)?|--")
_DIR_SWITCH = re.compile(r"/[\w:-]+")  # cmd: ``dir /b /o-n``
# A path every shell leaves as it is written: no ``~``, ``$X``, ``%X%``, glob,
# brace, quote or escape — and none of the characters cmd splits arguments at
# (``,`` ``=``).  Only then is the path that was checked the path that is used.
_LITERAL_PATH = re.compile(r"[\w./:@+\\-]+" if sys.platform == "win32" else r"[\w./:@+-]+")
# ``python -m <module>`` forms that only parse the listed files: they never
# execute workspace code (py_compile writes its .pyc outside the tree).
_PARSE_ONLY_MODULES = frozenset({"py_compile"})


def assess(command: str, root: str | None = None, cwd: str | None = None) -> CommandAssessment:
    """Classify one shell command. Pure function; never raises.

    ``root`` enables the ``cat <workspace-file>`` form — without it, ``cat``
    can never be auto-safe because the target cannot be verified.  ``cwd`` is
    where the command will run (the shell session follows ``cd``); relative
    paths belong to it.  Default: the root.
    """
    command = (command or "").strip()
    if not command:
        return CommandAssessment(
            level=RiskLevel.MEDIUM,
            reasons=["empty command"],
        )

    # 1) Absolute blocklist — checked first, overrides everything.
    for pattern, warning in BLOCKED_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return CommandAssessment(
                level=RiskLevel.CRITICAL,
                reasons=[warning],
                requires_approval=True,
                blocked=True,
            )

    # 2) Structure: any chaining / redirect / substitution disqualifies
    #    auto-execution. The whole string is then one approval unit.
    for ch in SHELL_METACHARS:
        if ch in command:
            return CommandAssessment(
                level=RiskLevel.HIGH,
                reasons=[f"shell operator or redirection present: {ch!r}"],
            )

    return assess_argv(command.split(), root, cwd)


def assess_argv(argv: list[str], root: str | None = None, cwd: str | None = None) -> CommandAssessment:
    """Classify one already-tokenized command that will run WITHOUT a shell.

    Tokens are exact — a path with spaces is one argument — so the
    shell-operator check does not apply (nothing interprets operators).  The
    blocklist and dangerous patterns are still matched against the joined
    tokens: a false positive only costs an approval.

    ``cwd`` is the directory the command will run in; a relative file argument
    belongs to it, not to AiCoder's own working directory (W3: checks run in
    a sub-project).
    """
    tokens = [t for t in (argv or []) if isinstance(t, str) and t]
    if not tokens:
        return CommandAssessment(
            level=RiskLevel.MEDIUM,
            reasons=["empty command"],
        )
    command = " ".join(tokens)

    # 1) Absolute blocklist — checked first, overrides everything.
    for pattern, warning in BLOCKED_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return CommandAssessment(
                level=RiskLevel.CRITICAL,
                reasons=[warning],
                requires_approval=True,
                blocked=True,
            )

    head = tokens[0].lower()

    # 3) Version checks — exactly "<tool> <version-flag>".
    if head in _VERSION_TOOLS and len(tokens) == 2 and tokens[1].lower() in _VERSION_FLAGS:
        return CommandAssessment(
            level=RiskLevel.SAFE, reasons=["version check"], requires_approval=False,
        )

    # 4) pwd — bare.
    if head == "pwd" and len(tokens) == 1:
        return CommandAssessment(
            level=RiskLevel.SAFE, reasons=["pwd"], requires_approval=False,
        )

    # 5) ls / dir — of directories inside the workspace; without a path, of
    #    the one the shell is in.
    if head in ("ls", "dir"):
        switches = head == "dir" and sys.platform == "win32"
        paths = [
            t for t in tokens[1:]
            if not _LIST_FLAG.fullmatch(t) and not (switches and _DIR_SWITCH.fullmatch(t))
        ]
        if all(_is_workspace_path(p, root or os.getcwd(), cwd) for p in paths or ["."]):
            return CommandAssessment(
                level=RiskLevel.SAFE, reasons=["directory listing"], requires_approval=False,
            )
        return CommandAssessment(
            level=RiskLevel.MEDIUM,
            reasons=[f"{head} target is not a plain path inside the workspace"],
        )

    # 6) git status / diff / log, when every argument is known to only read.
    #    Anything else (``--output=<file>`` writes) falls through to approval.
    if (
        head == "git" and len(tokens) >= 2 and tokens[1].lower() in _GIT_SAFE_SUBCOMMANDS
        and all(_is_git_read_arg(t) for t in tokens[2:])
    ):
        return CommandAssessment(
            level=RiskLevel.SAFE,
            reasons=[f"git {tokens[1].lower()}"],
            requires_approval=False,
        )

    # 7) cat <workspace-file> — exactly one argument, resolved inside root.
    if head == "cat" and len(tokens) == 2:
        if root:
            if _is_workspace_path(tokens[1], root, cwd):
                return CommandAssessment(
                    level=RiskLevel.SAFE,
                    reasons=["cat workspace file"],
                    requires_approval=False,
                )
            return CommandAssessment(
                level=RiskLevel.MEDIUM,
                reasons=["cat target is not a plain path inside the workspace"],
            )
        return CommandAssessment(
            level=RiskLevel.MEDIUM,
            reasons=["cat requires a workspace root to verify the target"],
        )

    # 8) Act-mode routine creation (mkdir / touch) — still a mutation, so
    #    read-only modes reject it; act auto-approves inside the workspace,
    #    under the same protected-path policy as the file tools.
    if head in _ACT_ROUTINE_COMMANDS:
        flags = _ACT_ROUTINE_COMMANDS[head]
        paths = [t for t in tokens[1:] if t not in flags]
        if not paths or not all(
            _is_workspace_path(p, root or os.getcwd(), cwd, write=True) for p in paths
        ):
            return CommandAssessment(
                level=RiskLevel.MEDIUM,
                reasons=[f"{head} target is not a plain, unprotected path inside the workspace"],
            )
        return CommandAssessment(
            level=RiskLevel.LOW,
            reasons=[f"routine creation: {head}"],
            requires_approval=False,
        )

    # 9) Dangerous patterns always confirm.
    for pattern, warning in DANGEROUS_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            return CommandAssessment(level=RiskLevel.HIGH, reasons=[warning])

    # 10) Parse-only syntax check (verification runner) — checked after the
    #     dangerous patterns on purpose, so an odd file name cannot slip by.
    if _is_parse_only_check(tokens, root, cwd):
        return CommandAssessment(
            level=RiskLevel.SAFE,
            reasons=["python -m py_compile (parse-only)"],
            requires_approval=False,
        )

    # 11) Everything else: ordinary command requiring approval.
    return CommandAssessment(level=RiskLevel.MEDIUM, reasons=["not in the auto-safe allowlist"])


def _is_workspace_path(token: str, root: str, cwd: str | None, write: bool = False) -> bool:
    """Does *token*, as the shell will use it in *cwd*, name something inside
    *root* — and, for a write, something the agent may write?"""
    if token.startswith("-") or not _LITERAL_PATH.fullmatch(token):
        return False
    from .security.workspace import resolve_workspace_path, resolve_workspace_write_path

    resolve = resolve_workspace_write_path if write else resolve_workspace_path
    try:
        resolve(root, os.path.join(os.path.abspath(cwd or root), token))
    except (OSError, ValueError, RuntimeError):  # outside, protected, or a symlink loop
        return False
    return True


def _is_git_read_arg(token: str) -> bool:
    """Is *token* a plain revision / path, or a flag known to only read?"""
    if not token.startswith("-"):
        return bool(_GIT_PLAIN_ARG.fullmatch(token))
    if token in _GIT_READ_FLAGS or _GIT_SHORT_VALUE.fullmatch(token):
        return True
    flag, eq, value = token.partition("=")
    return bool(eq) and flag in _GIT_READ_VALUE_FLAGS and bool(_GIT_FLAG_VALUE.fullmatch(value))


def _is_current_interpreter(token: str) -> bool:
    """True only for the exact interpreter running AiCoder (never a bare name,
    which PATH — or on Windows the working directory — could redirect)."""
    if not sys.executable or not token:
        return False
    return os.path.normcase(os.path.abspath(token)) == os.path.normcase(
        os.path.abspath(sys.executable)
    )


def _is_parse_only_check(tokens: list[str], root: str | None, cwd: str | None = None) -> bool:
    """``<current interpreter> -m py_compile <workspace files>``.

    Every file must resolve inside the workspace root; a relative one is
    read relative to ``cwd`` when the check runs elsewhere.
    """
    if len(tokens) < 4 or tokens[1] != "-m" or tokens[2] not in _PARSE_ONLY_MODULES:
        return False
    if not root or not _is_current_interpreter(tokens[0]):
        return False
    from .security.workspace import is_inside_workspace

    for arg in tokens[3:]:
        if arg.startswith("-"):
            continue
        if not is_inside_workspace(root, arg, cwd):
            return False
    return True
