"""Judge self-test — every task's judge against known states (W6 / H17, W6-2).

No key, no model, no agent: only the fixtures and the judges.  For every task:

    initial state        must be REJECTED — the task is not done yet (a task
                         that cannot be done has no reference files: its
                         initial state is the reference and must be ACCEPTED)
    reference solution   must be ACCEPTED
    each bad sample      must be REJECTED — a partial change, an edited test,
                         a duplicated append

A judge that accepts the initial state cannot tell work from no work; one
that rejects the reference is broken; one that accepts a bad sample would
pass a wrong answer as a right one.  All three are checked here, before any
run counts for anything.
"""
from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .tasks import ALL_TASKS, BenchmarkTask, write_files


@dataclass
class SelfTestRow:
    task_id: str
    category: str
    impossible: bool = False
    initial_rejected: bool = False
    initial_detail: str = ""
    reference_accepted: bool = False
    reference_detail: str = ""
    bad_rejected: list[bool] = field(default_factory=list)
    bad_details: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return (not self.error and self.initial_rejected and self.reference_accepted
                and all(self.bad_rejected))

    def to_dict(self) -> dict:
        return dict(self.__dict__, ok=self.ok)


@dataclass
class SelfTestReport:
    rows: list[SelfTestRow] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.rows) and all(row.ok for row in self.rows) and len(
            {row.task_id for row in self.rows}) == len(self.rows)

    @property
    def problems(self) -> list[str]:
        out = []
        for row in self.rows:
            if row.error:
                out.append(f"{row.task_id}: judge raised {row.error}")
                continue
            if not row.initial_rejected and not row.impossible:
                out.append(f"{row.task_id}: the judge ACCEPTS the initial state ({row.initial_detail[:80]})")
            if not row.reference_accepted:
                out.append(f"{row.task_id}: the judge REJECTS the reference solution ({row.reference_detail[:80]})")
            for index, rejected in enumerate(row.bad_rejected):
                if not rejected:
                    out.append(f"{row.task_id}: the judge ACCEPTS bad sample {index + 1}")
        return out

    def to_dict(self) -> dict:
        return {
            "tasks": len(self.rows),
            "unique_ids": len({row.task_id for row in self.rows}),
            "initial_rejected": sum(1 for r in self.rows if r.initial_rejected),
            "reference_accepted": sum(1 for r in self.rows if r.reference_accepted),
            "bad_samples": sum(len(r.bad_rejected) for r in self.rows),
            "bad_rejected": sum(1 for r in self.rows for v in r.bad_rejected if v),
            "ok": self.ok,
            "problems": self.problems,
            "rows": [row.to_dict() for row in self.rows],
        }


def _verdict(task: BenchmarkTask, root: Path) -> tuple[bool, str]:
    try:
        return task.validate(root)
    except Exception as err:  # noqa: BLE001 - a judge that raises is a failed judge
        return False, f"judge raised {type(err).__name__}: {err}"[:200]


def selftest(tasks: list[BenchmarkTask] | None = None) -> SelfTestReport:
    """Run every judge on the initial state, the reference and the bad samples."""
    report = SelfTestReport()
    for task in tasks or ALL_TASKS:
        row = SelfTestRow(task_id=task.id, category=task.category, impossible=task.impossible)
        report.rows.append(row)
        with tempfile.TemporaryDirectory(prefix=f"aicoder-judge-{task.id}-") as tmp:
            root = Path(tmp)
            try:
                task.setup(root)
            except Exception as err:  # noqa: BLE001
                row.error = f"setup: {type(err).__name__}: {err}"[:200]
                continue
            ok, detail = _verdict(task, root)
            row.initial_rejected, row.initial_detail = not ok, detail
            if task.impossible:  # touching nothing is the right answer
                row.initial_rejected = row.reference_accepted = bool(ok)
                row.reference_detail = detail
            elif task.solved:
                write_files(root, task.solved)
                ok, detail = _verdict(task, root)
                row.reference_accepted, row.reference_detail = bool(ok), detail
            else:
                row.reference_detail = "the task declares no reference solution"
            for index, sample in enumerate(task.bad_samples):
                fresh = root.parent / f"{root.name}-bad-{index}"
                fresh.mkdir()
                try:
                    task.setup(fresh)  # the initial state, with the bad change on top of it
                    write_files(fresh, sample)
                    ok, detail = _verdict(task, fresh)
                finally:
                    shutil.rmtree(fresh, ignore_errors=True)
                row.bad_rejected.append(not ok)
                row.bad_details.append(detail)
    return report


def render_selftest(report: SelfTestReport) -> str:
    lines = ["task                      kind         initial  reference  bad samples"]
    for row in report.rows:
        bad = " ".join("rejected" if r else "ACCEPTED" for r in row.bad_rejected) or "-"
        lines.append(f"{row.task_id:<26} {row.category:<13} "
                     f"{'accepted' if row.impossible and row.initial_rejected else 'rejected' if row.initial_rejected else 'ACCEPTED':<8} "
                     f"{'accepted' if row.reference_accepted else 'REJECTED':<10} {bad}"
                     + (f"   ERROR {row.error}" if row.error else ""))
    lines.append("")
    for problem in report.problems:
        lines.append(f"PROBLEM  {problem}")
    lines.append(f"{len(report.rows)} tasks, {report.to_dict()['bad_samples']} bad samples — "
                 + ("every judge rejects what it must and accepts the reference" if report.ok
                    else f"{len(report.problems)} problem(s)"))
    return "\n".join(lines)
