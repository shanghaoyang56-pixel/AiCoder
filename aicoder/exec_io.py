"""``aicoder exec`` — the run as a machine reads it (W6 / H16).

One task, no terminal.  Everything a consumer needs is on standard output,
one JSON object per line; everything meant for a human is on standard error.

The envelope of every line is fixed (:data:`ENVELOPE_FIELDS`):

    {"schema_version": 1, "task_id": "task-…", "run_id": "run-…", "seq": 7,
     "kind": "tool_result", "payload": {…}}

``kind`` is the kind of the run's event (``run_started``, ``model_call``,
``tool_call``, ``tool_result``, ``verification_result``, ``run_finished``,
…), ``payload`` that event's payload as the session log holds it, ``seq`` the
event's number in the session.  The contract, checked by :func:`read_exec_output`:

* the first line is ``run_started`` and the last is the ONE ``run_finished``
  of the stream's run — its payload is the :class:`RunResult` (status,
  finish_reason, changed files, checks, usage)
* ``seq`` grows by one per line (the first is 1, or more when the run
  continues an earlier attempt in the same session) and ``run_id`` never
  changes
* a run that ends normally has exactly one terminal state; a process that is
  killed, crashes or hits a fault point has none.  A stream without a
  ``run_finished`` line means *interrupted*, never *failed*: the consumer
  must not read a status into it.  The record that closes an interrupted
  attempt when the task is continued stays in the session log; it is not
  part of the stream of the attempt that continues it.

The exit code is the status (:data:`EXIT_CODES`): only ``succeeded`` is 0.
Nobody can answer a question here, so a confirmation is refused and the run
ends ``blocked`` (``approval_unavailable``) — never a silent approval.

**Asking a run to stop** (W7): ``--stop-file FILE``.  Java — the task
service — has no portable way to send a process SIGINT, and Windows has no
such signal at all; a file is the one channel that works everywhere.  While
the file does not exist the run goes on; once it exists, :attr:`ExecIO.cancel_requested`
is true, the graph sees it at its next safe point (before a model call,
before a tool, before a check — never in the middle of a write) and ends the
run as ``cancelled / user_cancelled``: a terminal state like any other, exit
code 6.  A run inside a long tool call stops when the call returns; ending it
sooner is the caller's decision (and leaves no terminal state).
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field

from .events.serializer import event_to_dict
from .harness.completion import without_decline_marker
from .harness.result import RUN_STARTED_EVENT, TERMINAL_STATUSES, RunResult
from .io import InputOutput

EXEC_SCHEMA_VERSION = 1

#: The fields of every line — exactly these, in this order.
ENVELOPE_FIELDS: tuple[str, ...] = (
    "schema_version", "task_id", "run_id", "seq", "kind", "payload",
)

TERMINAL_KIND = "run_finished"

#: Exit code by run status.  ``usage`` is "nothing ran" (bad arguments, no
#: key, no such task to continue): there are no events and no terminal state.
#: There is no code for "the run ended without a terminal state": exec writes
#: one when the runtime hands back a result without having recorded it, and a
#: process that dies around the run leaves no code of its own at all.
EXIT_CODES: dict[str, int] = {
    "succeeded": 0,
    "failed": 1,
    "usage": 2,
    "blocked": 3,
    "unverified": 4,
    "budget_exhausted": 5,
    "cancelled": 6,
}

EXIT_CODE_NAMES: dict[int, str] = {code: name for name, code in EXIT_CODES.items()}


def exit_code_for(status: str) -> int:
    """The process exit code of a run that ended in *status*."""
    return EXIT_CODES.get(status, EXIT_CODES["failed"])


def envelope(record, task_id: str = "") -> dict:
    """The stdout line for one event record (or its ``event_to_dict`` form).

    ``task_id`` is the RUN's task; only a ``run_started`` / ``run_finished``
    payload carries it.  A ``verification_result`` payload has a ``task_id``
    too — the check's id (``syntax_check``) — which is not it.
    """
    event = event_to_dict(record) if hasattr(record, "kind") else dict(record)
    payload = event.get("payload") or {}
    kind = str(event.get("kind") or "")
    if kind in (RUN_STARTED_EVENT, TERMINAL_KIND) and payload.get("task_id"):
        task_id = str(payload["task_id"])
    run_id = str(event.get("run_id") or payload.get("run_id") or "")
    return {
        "schema_version": EXEC_SCHEMA_VERSION,
        "task_id": task_id,
        "run_id": run_id,
        "seq": int(event.get("seq") if event.get("seq") is not None else -1),
        "kind": kind,
        "payload": payload,
    }


@dataclass
class ExecStream:
    """What :func:`read_exec_output` makes of a process's standard output."""

    events: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def terminal(self) -> dict | None:
        """The one terminal state, or None — the process was interrupted."""
        finished = [e for e in self.events if e["kind"] == TERMINAL_KIND]
        return finished[0] if len(finished) == 1 else None

    @property
    def interrupted(self) -> bool:
        return self.terminal is None

    @property
    def run_id(self) -> str:
        return next((e["run_id"] for e in self.events if e["run_id"]), "")

    @property
    def task_id(self) -> str:
        return next((e["task_id"] for e in self.events if e["task_id"]), "")

    @property
    def status(self) -> str:
        """``succeeded`` / ``failed`` / … or ``interrupted``."""
        return str(self.terminal["payload"].get("status")) if self.terminal else "interrupted"

    def result(self) -> RunResult | None:
        return RunResult.from_dict(self.terminal["payload"]) if self.terminal else None

    def of(self, *kinds: str) -> list[dict]:
        return [e["payload"] for e in self.events if e["kind"] in kinds]


def read_exec_output(stdout: str) -> ExecStream:
    """Parse a process's standard output against the contract.

    Anything that breaks the contract is a problem on the stream, never an
    exception: a consumer gets to see what came out.
    """
    stream = ExecStream()
    previous_seq = 0  # the first line's seq is free: 1, or more when the run continues an earlier attempt
    for number, raw in enumerate(stdout.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            stream.problems.append(f"line {number}: not JSON: {line[:80]!r}")
            continue
        if not isinstance(event, dict):
            stream.problems.append(f"line {number}: not an object")
            continue
        if tuple(event) != ENVELOPE_FIELDS:
            stream.problems.append(f"line {number}: fields {tuple(event)} != {ENVELOPE_FIELDS}")
        if event.get("schema_version") != EXEC_SCHEMA_VERSION:
            stream.problems.append(f"line {number}: schema_version {event.get('schema_version')!r}")
        seq = event.get("seq")
        if not isinstance(seq, int) or (previous_seq and seq != previous_seq + 1):
            stream.problems.append(f"line {number}: seq {seq!r} does not follow {previous_seq}")
        else:
            previous_seq = seq
        if stream.events and event.get("run_id") != stream.run_id:
            stream.problems.append(f"line {number}: run_id changed")
        stream.events.append(event)
    if not stream.events:
        stream.problems.append("no events")
    else:
        if stream.events[0]["kind"] != RUN_STARTED_EVENT:
            stream.problems.append(f"first line is {stream.events[0]['kind']}, not {RUN_STARTED_EVENT}")
        finished = [e for e in stream.events if e["kind"] == TERMINAL_KIND]
        if len(finished) > 1:
            stream.problems.append(f"{len(finished)} terminal states")
        elif finished and stream.events[-1] is not finished[0]:
            stream.problems.append("a terminal state is not the last line")
        elif finished and str(finished[0]["payload"].get("status")) not in TERMINAL_STATUSES:
            stream.problems.append(f"terminal status {finished[0]['payload'].get('status')!r} is not terminal")
    return stream


def _utf8_writer(stream):
    """``write(text)``: UTF-8 to *stream*, whatever encoding it was given.

    Writes go to the stream's bytes directly — no ``TextIOWrapper`` over a
    stream the process owns, because a wrapper closes it when it is collected.
    """
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        def write(text: str) -> None:
            stream.write(text)
            stream.flush()
    else:
        def write(text: str) -> None:
            buffer.write(text.encode("utf-8", errors="replace"))
            buffer.flush()
    return write


class _Sink:
    """What ``print`` needs from ``sys.stdout``: text in, UTF-8 bytes out."""

    encoding = "utf-8"

    def __init__(self, stream):
        self._write = _utf8_writer(stream)

    def write(self, text: str) -> None:
        self._write(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


class ExecIO(InputOutput):
    """The IO of an unattended run: events out, diagnostics to stderr.

    ``attach_event_store`` (called by the orchestrator when a run starts)
    turns every event of the run into a stdout line, flushed at once — a
    process that dies mid-run leaves everything it wrote up to there.  With
    ``json_lines=False`` the events are kept but not written; the caller
    prints a summary instead.
    """

    unattended = True

    def __init__(self, *, out=None, err=None, json_lines: bool = True, stop_file=None):
        super().__init__(pretty=False, yes=False)
        self.console = None  # nothing of this run goes through a renderer
        self.json_lines = json_lines
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self._emit = _utf8_writer(self.out)
        self._log_to = _utf8_writer(self.err)
        self.events: list[dict] = []
        self.terminal: dict | None = None
        self.run_id = ""
        self.task_id = ""
        self.approvals_denied: list[str] = []
        self.withheld: list[str] = []  # records before run_started, by kind
        #: ``--stop-file``: while this path does not exist the run goes on.
        self.stop_file = os.fspath(stop_file) if stop_file else None
        self._stop_announced = False
        self._cancel_requested = False

    @property
    def cancel_requested(self) -> bool:
        """Has somebody asked this run to stop?  The graph reads this at its
        safe points (``graph.nodes._raise_if_cancelled``) and ends the run as
        ``cancelled``.  For an unattended run the request is the stop file —
        there is nobody at a keyboard and no handler for a signal."""
        return self._cancel_requested or self._stop_requested()

    @cancel_requested.setter
    def cancel_requested(self, value: bool) -> None:
        # The runtime resets the flag when a run starts (``_begin_run``).  The
        # stop file is not a flag of this run: it is the caller's request, and
        # it stands until the caller removes the file.
        self._cancel_requested = bool(value)

    def _stop_requested(self) -> bool:
        if not self.stop_file or not os.path.exists(self.stop_file):
            return False
        if not self._stop_announced:
            self._stop_announced = True
            self.tool_warning(f"stop requested ({self.stop_file} exists): the run ends at its next safe point")
        return True

    @property
    def log_sink(self) -> _Sink:
        """What ``sys.stdout`` is pointed at while the run goes on: anything
        anyone prints lands in the log, never in the stream."""
        return _Sink(self.err)

    # -- events -> stdout -------------------------------------------------------
    def attach_event_store(self, event_store) -> None:
        event_store.subscribe(self.on_event)

    def on_event(self, record) -> dict | None:
        """Write one event; None when it is not part of this run's stream."""
        event = event_to_dict(record)
        kind = event.get("kind") or ""
        payload = event.get("payload") or {}
        if not self.run_id and kind != RUN_STARTED_EVENT:
            # Before this attempt opened there is exactly one kind of record:
            # the one that closes the interrupted attempt it continues (it
            # belongs to that attempt's log, not to this stream).
            self.withheld.append(f"{kind} ({payload.get('run_id') or record.run_id})")
            return None
        if kind == RUN_STARTED_EVENT:
            self.run_id = str(payload.get("run_id") or record.run_id or "")
            self.task_id = str(payload.get("task_id") or "")
        line = envelope(event, self.task_id)
        self.events.append(line)
        if self.json_lines:
            self._write(line)
        if kind == TERMINAL_KIND:
            self.terminal = line
        return line

    def ensure_terminal(self, result: RunResult) -> dict | None:
        """The terminal state of *result*, written here when the run did not
        write one (a failure before the run had an event store).  None when
        the stream already ended: there is never a second."""
        if self.terminal is not None:
            return None
        payload = result.to_dict()
        line = {
            "schema_version": EXEC_SCHEMA_VERSION,
            "task_id": result.task_id or self.task_id,
            "run_id": result.run_id or self.run_id,
            "seq": (self.events[-1]["seq"] if self.events else 0) + 1,
            "kind": TERMINAL_KIND,
            "payload": payload,
        }
        self.events.append(line)
        if self.json_lines:
            self._write(line)
        self.terminal = line
        return line

    def _write(self, line: dict) -> None:
        # ASCII-safe JSON: readable whatever encoding the pipe on the other
        # end assumes; a payload is never allowed to break the run.
        self._emit(json.dumps(line, ensure_ascii=True, default=str) + "\n")

    def summary(self, result: RunResult) -> None:
        """The human form (``exec`` without ``--json``): what came of the run."""
        if result.final_response:
            self._emit(result.final_response.rstrip() + "\n")
        changed = ", ".join(sorted(result.changed_files)) or "none"
        code = exit_code_for(result.status)
        self._emit(f"[run] {result.status} — {result.reason}\n"
                   f"changed: {changed}\n"
                   f"exit: {code} ({EXIT_CODE_NAMES.get(code, 'failed')})\n")

    # -- diagnostics -> stderr --------------------------------------------------
    # The step events already put every thought, action, observation and
    # final answer on the IO (``agent_events.emit_step_event``); the streamed
    # pieces are the same text and are not logged again.
    def _log(self, text: str) -> None:
        self._log_to(text.rstrip("\n") + "\n")

    def tool_output(self, message="", bold=False):
        if str(message).strip():
            self._log(str(message))

    def tool_error(self, message=""):
        self._log(f"Error: {message}")

    def tool_warning(self, message=""):
        self._log(f"Warning: {message}")

    def print_streaming(self, chunk):
        pass

    def print_assistant_output(self, text):
        text = without_decline_marker(str(text))
        if text.strip():
            self._log(str(text).rstrip())

    def finalize_streaming(self, full_text, is_intermediate=False):
        pass

    def user_input(self, message, log_only=True):
        pass

    # -- nobody to ask ----------------------------------------------------------
    def get_input(self, *args, **kwargs):
        raise RuntimeError("aicoder exec is non-interactive: it cannot wait for input")

    def confirm_ask(self, question, default="y"):
        return self._refuse(question)

    def approval_request(self, question, diff=None):
        return self._refuse(question)

    def request_structured_approval(self, kind, description, preview=""):
        return self._refuse(description)

    def _refuse(self, question) -> bool:
        first = next((part.strip() for part in str(question).splitlines() if part.strip()), "")
        self.approvals_denied.append(first)
        self.tool_warning(f"needs an approval, but this run has nobody to ask: {first}")
        return False
