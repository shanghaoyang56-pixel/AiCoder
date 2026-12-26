"""Failure reports — what a failed check actually said (W3 / H09).

A check's raw output is not something a model can act on: a Maven run
prints a hundred lines before the first failing test, and its first 500
characters say nothing about it.  This module turns the output of one check
into the three things a fix needs — WHICH test failed, WHERE, and WHAT went
wrong — and tells a code problem apart from an environment problem:

    collect()      structured failures from the JUnit XML and the tool's text
    signature()    a fingerprint, to tell "the same error again" from a new one
    format_failure() / format_failures()
                   the model-facing text

Sources, by check:

    pytest ``--junitxml`` / Maven surefire ``TEST-*.xml``
                   test name, message, and the frame in project code
    Maven text     compilation errors (file, line, column, message) and
                   environment failures (dependencies that cannot be resolved)
    tsc text       ``file(line,col): error TS1234: ...`` diagnostics
    py_compile     ``File "x.py", line N`` + the ``SyntaxError`` line

Every failure is a plain dict so it survives events, state and JSON:

    {"test": ..., "kind": ..., "message": ..., "location": ..., "detail": ...}

Locations are relative to the directory the check ran in; the caller knows
that directory's place in the workspace and prefixes it.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

MAX_MESSAGE = 300
MAX_DETAIL = 500
MAX_FAILURES = 20  # what a report carries; the complete output stays in the log
MAX_LINT = 200  # more: they are compared with the ones found before the run

#: Stack frames that are never where the problem is: the JDK and the test and
#: web frameworks.  The first frame outside them is the project's own code.
_FRAMEWORK_PACKAGES = (
    "java.", "javax.", "jakarta.", "jdk.", "sun.", "com.sun.", "kotlin.", "kotlinx.",
    "org.junit.", "org.springframework.", "org.assertj.", "org.hamcrest.", "org.mockito.",
    "org.opentest4j.", "org.apiguardian.", "junit.", "io.qameta.allure.",
    "org.apache.maven.", "org.codehaus.plexus.", "com.fasterxml.", "tools.jackson.",
)
_TEST_CLASS = re.compile(r"(Test|Tests|IT|Spec)(\$.*)?$")

_FRAME = re.compile(r"^\s*at\s+([\w$]+(?:\.[\w$]+)*)\.([\w$<>]+)\(([\w$.]+):(\d+)\)\s*$")
_PYTEST_PLACE = re.compile(r"^(.+?):(\d+): (?:in )?([\w:.\[\]]+)\s*$", re.MULTILINE)
_TSC = re.compile(r"^(.+?)\((\d+),(\d+)\): error (TS\d+): (.*)$", re.MULTILINE)
# ruff's concise form and flake8: ``path:line:col: CODE message``; ruff's
# full form: ``CODE message`` with `` --> path:line:col`` on the next line
_LINT_LINE = re.compile(r"^(.+?):(\d+):\d+: ([A-Z]+\d+|[a-z]+(?:-[a-z]+)+):? (?:\[\*\] )?(.*)$", re.MULTILINE)
_LINT_BLOCK = re.compile(
    r"^([A-Z]+\d+|[a-z]+(?:-[a-z]+)+):? (?:\[\*\] )?(.*)\n\s*--> (.+?):(\d+):\d+\s*$", re.MULTILINE)
_PY_FILE = re.compile(r'^\s*File "(.+?)", line (\d+)', re.MULTILINE)
_PY_ERROR = re.compile(r"^\s*([\w.]*(?:Error|Exception|Warning)): (.*)$")
_MAVEN_SOURCE = re.compile(r"^\[ERROR\]\s*(.+?):\[(\d+),(\d+)\]\s*(.*)$", re.MULTILINE)
_SUMMARY = re.compile(  # the one line a Maven or pytest run is summed up by
    r"^(?:\[(?:INFO|ERROR|WARNING)\]\s*)?(Tests run:.*|\d+ (?:passed|failed|error|skipped)\b.*)$"
)
_MAVEN_INFRA: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("dependency_unresolved", (
        "Could not resolve dependencies", "Could not transfer artifact",
        "Could not find artifact", "could not be resolved", "Failed to collect dependencies",
        "Failed to read artifact descriptor", "Offline mode", "non-resolvable parent POM",
        "Non-resolvable import POM",
    )),
    ("environment_error", (
        "The forked VM terminated without properly saying goodbye",
        "Could not create the Java Virtual Machine",
        "Error occurred during initialization of VM",
        "Corrupted STDOUT by directly writing to native stream in forked JVM",
        # the wrapper script itself could not start Maven (distribution not
        # cached and not downloadable, properties file unreadable)
        "Cannot start maven from wrapper", "distributionUrl is not valid",
        "Could not find Maven distribution directory", "fail to move MAVEN_HOME",
    )),
)


def _clip(text: str, limit: int = MAX_MESSAGE) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


@dataclass
class CheckReport:
    """What one finished check said, beyond its exit code.

    ``failures``      structured problems, at most ``MAX_FAILURES``
    ``kind``          "tests" | "build" | "syntax" | "types" | "lint" | "" — what failed
    ``environment``   a reason code when the run failed for reasons that are
                      not in the code; nothing here is repaired by editing
    ``preview``       the short human-readable excerpt kept on the result
    ``note``          why a failure has no structured details when it has
                      none — a report that could not be read, never silence
    """

    failures: list[dict] = field(default_factory=list)
    kind: str = ""
    environment: str = ""
    preview: str = ""
    note: str = ""


# ---------------------------------------------------------------------------
# Where a check keeps its artifacts
# ---------------------------------------------------------------------------


def artifacts_dir(root: str, *parts: str) -> Path:
    """``<root>/.aicoder/checks`` — where a check's report and log go.

    Inside the workspace, next to the session's events: the command
    authorization only allows workspace paths, and the evidence of every
    round stays with the session.  The directory is the agent's STATE — the
    agent itself may not write there.  Falls back to the OS temp directory
    when the workspace cannot hold it.
    """
    path = Path(*parts)
    candidates = (Path(root, ".aicoder", "checks"), Path(tempfile.gettempdir(), "aicoder-checks"))
    for directory in candidates:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            return directory / path
        except OSError:
            continue
    return Path(tempfile.gettempdir(), "aicoder-checks", path)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def collect(
    task, output: str, exit_code: int | None, cwd: Path, started: float = 0.0,
) -> CheckReport:
    """Read one finished process: its output, its exit code and, for test
    runners, the report files it wrote (only those newer than *started*)."""
    output = (output or "").replace("\r\n", "\n").strip()
    if exit_code == 0:
        return CheckReport(preview=_passed_summary(output))
    if task.tool == "maven":
        return _maven(output, cwd, started)
    if task.task_id == "test_subset":
        return _pytest(output, junit_report(task.argv))
    if task.tool == "node":
        return CheckReport(_tsc(output), "types", "", _diagnostics(output, _TSC))
    if task.task_id == "syntax_check":
        return CheckReport(_python_syntax(output), "syntax", "", _tail(output))
    if task.task_id == "lint":
        found = _lint(output)
        return CheckReport(found, "lint" if found else "", "", _tail(output))
    return CheckReport(preview=_tail(output))


def junit_report(argv: list[str]) -> str:
    """The ``--junitxml=`` path of a planned pytest command, or ``""``."""
    for arg in argv or ():
        if arg.startswith("--junitxml="):
            return arg.split("=", 1)[1]
    return ""


def signature(task_id: str, failures: list[dict], fallback: str = "") -> str:
    """A fingerprint of one check's failure — equal iff the same tests failed
    with the same messages.  Without structured failures it hashes the error
    lines of the output (duration and progress lines left out)."""
    if failures:
        key = repr(sorted(
            (f.get("test", ""), f.get("kind", ""), f.get("message", "")) for f in failures
        ))
    else:
        lines = [line.rstrip() for line in fallback.replace("\r\n", "\n").splitlines()]
        key = repr([
            line for line in lines
            if line.strip() and not line.startswith(("[INFO]", "Picked up"))
        ])
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def format_failure(failure: dict, indent: str = "  ") -> str:
    """One failure on up to three short lines: name, place, message."""
    kind = failure.get("kind", "")
    tag = f"  [{kind}]" if kind in ("error", "build") else ""
    lines = [f"{indent}- {failure.get('test', '')}{tag}"]
    where = failure.get("location", "")
    if where:
        function = failure.get("function", "")
        lines.append(f"{indent}  at {where}" + (f" ({function})" if function else ""))
    message = (failure.get("message") or "").splitlines()
    if message and message[0].strip():
        lines.append(f"{indent}  {message[0].strip()}")
    return "\n".join(lines)


def format_failures(failures: list[dict], limit: int = 8, indent: str = "  ") -> str:
    if not failures:
        return ""
    shown = [format_failure(f, indent) for f in failures[:limit]]
    if len(failures) > limit:
        shown.append(f"{indent}... and {len(failures) - limit} more (see the check log)")
    return "\n".join(shown)


# ---------------------------------------------------------------------------
# JUnit XML — pytest and surefire
# ---------------------------------------------------------------------------


def junit_cases(xml_path: Path) -> list[dict]:
    """The test cases of one JUnit report file.

    Only ``<testcase>`` elements are read — a surefire file also lists every
    system property of the forked JVM (home directory, class path, user
    name), none of which belongs in a report.
    """
    return read_junit(xml_path)[0]


def read_junit(xml_path: Path) -> tuple[list[dict], str]:
    """(cases, problem) of one JUnit report file; ``problem`` says why the
    cases are empty when they are — never silently.

    A report written a moment ago can be briefly locked on Windows (an
    antivirus or index scanner reading the new file); opening it is retried
    before it is given up, so one slow scan does not turn a failed check
    into "failed, with nothing to say".
    """
    try:
        root = _open_report(xml_path)
    except (ET.ParseError, OSError, ValueError) as exc:
        return [], f"could not be read ({type(exc).__name__}: {exc})"
    cases: list[dict] = []
    for case in root.iter("testcase"):
        problem, status = None, "passed"
        for tag, outcome in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
            found = case.find(tag)
            if found is not None:
                problem, status = found, outcome
                break
        cases.append({
            "class": case.get("classname", ""),
            "name": case.get("name", ""),
            "status": status,
            "type": (problem.get("type", "") if problem is not None else ""),
            "message": (problem.get("message", "") if problem is not None else ""),
            "body": (problem.text or "") if problem is not None else "",
        })
    return cases, ""


def _open_report(xml_path: Path):
    """The root element of a JUnit report; a file that is locked right now is
    asked for again (50, 100, 200, 400 ms) before the error is passed on."""
    delay = 0.05
    while True:
        try:
            with Path(xml_path).open("rb") as handle:
                return ET.parse(handle).getroot()
        except OSError:
            if delay > 0.5:
                raise
            time.sleep(delay)
            delay *= 2


def _case_failure(case: dict, cwd: Path | None = None) -> dict:
    body = case["body"]
    place = _pytest_place(body)
    if not place[0]:
        place = _java_frame(body, cwd)
    type_name = case["type"].rsplit(".", 1)[-1]
    message = case["message"].strip()
    if type_name:
        # surefire splits "java.lang.XyzException: detail" into type + message
        message = f"{type_name}: {message}" if message and message != type_name else type_name
    if not message:
        message = _first_line(body)
    return {
        "test": f"{case['class']}.{case['name']}" if case["class"] else case["name"],
        "kind": case["status"],
        "message": _clip(message),
        "location": place[0],
        "function": place[1],
        "detail": _clip(body, MAX_DETAIL),
    }


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _java_frame(body: str, cwd: Path | None = None) -> tuple[str, str]:
    """(location, function) of the first stack frame in the project's own
    code — a test frame only when nothing else of the project is on the stack.
    Frames of the JDK's modules (``java.base/...``) do not match the pattern
    and drop out by themselves.

    A stack frame names only ``File.java:line``; under the Maven layout the
    file lives at ``src/{main,test}/java/<package path>/`` — resolved to that
    when it is really there, so the location is a path one can open."""
    fallback = ""
    for line in body.splitlines():
        m = _FRAME.match(line)
        if not m:
            continue
        owner, function, file, line_no = m.groups()
        package = owner.rsplit(".", 1)[0] if "." in owner else ""
        cls = owner.rsplit(".", 1)[-1]
        if package.startswith(_FRAMEWORK_PACKAGES):
            continue
        is_test = bool(_TEST_CLASS.search(cls))
        where = _source_path(package, file, is_test, cwd) or file
        where = f"{where}:{line_no}"
        if not fallback:
            fallback = where
        if not is_test:
            return where, f"{cls}.{function}"
    return fallback, ""


def _source_path(package: str, file: str, is_test: bool, cwd: Path | None) -> str:
    if not cwd or not package:
        return ""
    for root in (("src/test/java",) if is_test else ()) + ("src/main/java",):
        candidate = f"{root}/{package.replace('.', '/')}/{file}"
        if (cwd / candidate).is_file():
            return candidate
    return ""


def _pytest_place(body: str) -> tuple[str, str]:
    """Where a pytest failure was raised — the ``file:line: Exception`` line
    at the end of its traceback."""
    places = _PYTEST_PLACE.findall(body)
    return (f"{places[-1][0]}:{places[-1][1]}", "") if places else ("", "")


def _pytest(output: str, report: str) -> CheckReport:
    if report:
        cases, problem = read_junit(Path(report))
    else:
        cases, problem = [], "the command writes no --junitxml report"
    failing = [c for c in cases if c["status"] in ("failed", "error")]
    if failing:
        found = [_case_failure(c) for c in failing[:MAX_FAILURES]]
        return CheckReport(found, "tests", "", _summary(output))
    broken_markers = ("INTERNALERROR", "ERROR: usage error", "ERROR: not found")
    broken = any(marker in output for marker in broken_markers)
    note = f"JUnit report {problem}" if problem else ""
    return CheckReport([], "", "execution_error" if broken else "", _tail(output), note)


def _summary(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if _SUMMARY.match(line.strip())]
    return _clip(lines[-1] if lines else _tail(output))


# ---------------------------------------------------------------------------
# Maven
# ---------------------------------------------------------------------------


def _maven(output: str, cwd: Path, started: float) -> CheckReport:
    reports = _fresh_reports(cwd / "target" / "surefire-reports", started)
    cases: list[dict] = []
    unreadable: list[str] = []
    for path in reports:
        found, problem = read_junit(path)
        cases += found
        if problem:
            unreadable.append(f"{path.name} {problem}")
    note = "; ".join(unreadable) or ("" if reports else "no surefire report under target/surefire-reports")
    failing = [c for c in cases if c["status"] in ("failed", "error")]
    if failing:
        return CheckReport(
            [_case_failure(c, cwd) for c in failing[:MAX_FAILURES]], "tests", "", _summary(output),
        )

    environment = _maven_environment(output)
    if environment:
        return CheckReport([], "", environment, _error_lines(output))

    if "COMPILATION ERROR" in output:
        failures = [
            {"test": "compilation", "kind": "build",
             "message": _clip(f"line {m.group(2)}:{m.group(3)} {m.group(4)}"),
             "location": f"{_relative(m.group(1), cwd)}:{m.group(2)}",
             "detail": ""}
            for m in _MAVEN_SOURCE.finditer(output)
        ]
        return CheckReport(failures, "build", "", _error_lines(output))
    return CheckReport([], "", "", _error_lines(output), note)


def _fresh_reports(directory: Path, started: float) -> list[Path]:
    """Surefire reports of THIS run — a report left by an earlier run says
    nothing about the current version."""
    try:
        reports = directory.glob("TEST-*.xml")
        return sorted(p for p in reports if not started or p.stat().st_mtime >= started - 1)
    except OSError:
        return []


def _maven_environment(output: str) -> str:
    for reason, markers in _MAVEN_INFRA:
        if any(marker in output for marker in markers):
            return reason
    return ""


def _relative(path: str, cwd: Path) -> str:
    """A path as Maven prints it — possibly ``/D:/x/y`` on Windows, possibly
    relative — made relative to the project directory, posix."""
    path = re.sub(r"^/([A-Za-z]:/)", r"\1", path.strip())
    try:
        if os.path.isabs(path):
            path = os.path.relpath(path, cwd)
    except ValueError:  # another drive
        pass
    return path.replace("\\", "/")


# ---------------------------------------------------------------------------
# tsc and py_compile text
# ---------------------------------------------------------------------------


def _tsc(output: str) -> list[dict]:
    return [
        {"test": f"{m.group(1)}({m.group(2)},{m.group(3)})", "kind": "types",
         "message": _clip(f"{m.group(4)}: {m.group(5)}"), "location": f"{m.group(1)}:{m.group(2)}",
         "detail": ""}
        for m in _TSC.finditer(output)
    ][:MAX_FAILURES]


def _python_syntax(output: str) -> list[dict]:
    """py_compile stops at the first broken file: one failure at most."""
    failures: list[dict] = []
    for m in _PY_FILE.finditer(output):
        following = output[m.end():].lstrip("\n").splitlines()[:4]
        matches = (_PY_ERROR.match(line) for line in following)
        error = next((e for e in matches if e), None)
        message = f"{error.group(1)}: {error.group(2)}" if error else _first_line("\n".join(following))
        failures.append({
            "test": m.group(1), "kind": "syntax",
            "message": message,
            "location": f"{m.group(1)}:{m.group(2)}",
            "detail": _clip("\n".join(following[:2]), MAX_DETAIL),
        })
    return failures


def _lint(output: str) -> list[dict]:
    """One entry per problem.  Its name — file, rule, message, and a counter
    for repeats — holds no line number of its own: an edit above moves an old
    problem without making it a new one."""
    found = [(m[1], m[2], m[3], m[4]) for m in _LINT_LINE.finditer(output)]
    found += [(m[3], m[4], m[1], m[2]) for m in _LINT_BLOCK.finditer(output)]
    seen: dict[str, int] = {}
    failures = []
    for path, line, code, message in found[:MAX_LINT]:
        path, message = path.replace("\\", "/"), message.strip()
        name = f"{path} {code} " + re.sub(r"\bline \d+", "line N", message)
        seen[name] = seen.get(name, 0) + 1
        failures.append({
            "test": name if seen[name] == 1 else f"{name} (#{seen[name]})",
            "kind": "lint", "message": "", "location": f"{path}:{line}", "detail": "",
        })
    return failures


# ---------------------------------------------------------------------------
# Excerpts
# ---------------------------------------------------------------------------


def _nonempty(output: str) -> list[str]:
    return [line.rstrip() for line in output.splitlines() if line.strip()]


def _tail(output: str, lines: int = 4, limit: int = 500) -> str:
    return _clip("\n".join(_nonempty(output)[-lines:]), limit)


def _passed_summary(output: str) -> str:
    """The one line a passed check is summed up by: its test count if it has
    one, else its last line."""
    lines = [line.strip() for line in output.splitlines() if _SUMMARY.match(line.strip())]
    kept = lines[-1:] or _nonempty(output)[-1:]
    return _clip("\n".join(kept))


def _error_lines(output: str, limit: int = 500) -> str:
    noise = ("Help", "re-run Maven", "read the following articles", "For more information",
             "full stack trace", "repeat the build", "-X to enable")
    kept = [
        line for line in _nonempty(output)
        if line.startswith("[ERROR]") and not any(n in line for n in noise)
    ]
    return _clip("\n".join(kept[:10]) if kept else _tail(output), limit)


def _diagnostics(output: str, pattern: re.Pattern, limit: int = 500) -> str:
    kept = [m.group(0).strip() for m in pattern.finditer(output)][:10]
    return _clip("\n".join(kept) if kept else _tail(output), limit)
