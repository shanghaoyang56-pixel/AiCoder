"""``git diff / log / status`` are auto-safe only while they just read.

Attack: ``git diff --output=<file>`` writes a file. Judged SAFE, it ran in the
read-only modes without a prompt and its write was never recorded.
"""
import pytest

from aicoder.permission_service import evaluate
from aicoder.shell_policy import RiskLevel, assess, assess_argv

WRITING = [
    "git diff --output=src/x.py",
    "git diff --output src/x.py",
    "git log -p --output=src/x.py",
    "git diff HEAD~1 -- a.py --output=x",
    "git diff --outpu=x",  # git accepts abbreviations
    'git diff "--output=x"',  # the shell removes quoting
    "git diff '--output=x'",
    "git diff \\--output=x",
    "git diff --out\\put=x",
    'git diff --stat"" ""--output=x',
    "git diff ^--output=x",  # cmd.exe escape
    "git diff $X",
    "git diff a$X",
    "git diff %X%",
    "git diff !X!",
    "git diff *",  # may expand to a file named --output=x
    "git diff --ext-diff",  # runs a program
]

READING = [
    "git status",
    "git status --short --branch",
    "git status --porcelain=v1 -uall",
    "git diff",
    "git diff --cached --stat",
    "git diff HEAD~3 HEAD^ -- src/a.py",
    "git diff main..feature -U10 --name-only",
    "git log --oneline -20",
    "git log -n 5 --graph --all --decorate",
    "git log --since=2.weeks --author=someone --format=%h",
    "git log -p --follow -- aicoder/main.py",
]


@pytest.mark.parametrize("command", WRITING)
def test_not_auto_safe(command):
    verdict = assess(command)
    assert verdict.level not in (RiskLevel.SAFE, RiskLevel.LOW)
    assert verdict.requires_approval


@pytest.mark.parametrize("command", WRITING)
@pytest.mark.parametrize("mode", ["sniff", "plan"])
def test_denied_in_read_only_modes(mode, command, tmp_path):
    decision = evaluate(mode, "run_shell", {"command": command}, root=str(tmp_path))
    assert decision.behavior == "deny"


def test_act_mode_asks(tmp_path):
    decision = evaluate("act", "run_shell", {"command": WRITING[0]}, root=str(tmp_path))
    assert decision.behavior == "ask"


def test_exact_arguments_are_checked_too():
    assert not assess_argv(["git", "diff", "--output=a b.py"]).auto_safe


@pytest.mark.parametrize("command", READING)
def test_reading_stays_auto_safe(command):
    assert assess(command).auto_safe


def test_the_written_file_is_not_reported_as_no_effect():
    """The handler takes "no effect" from the same verdict."""
    from aicoder.tools.handlers.run_shell_handler import _scope_level, _shell_effects

    command = "git diff --output=src/x.py"
    effects = _shell_effects(command, None, _scope_level(command, None))
    assert effects
