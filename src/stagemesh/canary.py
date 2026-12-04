"""Delivery canary: how often do real tasks reach a pull request with nobody stepping in?

It reads a ``run-window`` JSON report, counts per task whether work was delivered and whether anyone had to act, and keeps a
history so that a change to StageMesh can be judged by the delivery rate and not only by passing tests.

A task is *delivered* when its outcome is ``done`` and a pull request exists (or the work was landed locally in local mode).
A delivery is *unaided* when no stop on the way needed a person: every stop was system-owned and auto-recoverable.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import TypedDict

from .stop_taxonomy import SYSTEM, classify_stop

_DELIVERED_LANDINGS = frozenset({"pr_opened", "locally_integrated"})


class StopRow(TypedDict):
    owner: str
    auto_recoverable: bool
    action: str
    reason: object


class TaskRow(TypedDict):
    task_id: str
    delivered: bool
    unaided: bool
    outcome: object
    stop_reason: object
    owner: str | None
    action: str | None
    pr_url: object


class Summary(TypedDict):
    attempted: int
    delivered: int
    unaided: int
    delivery_rate: float
    unaided_rate: float
    window_stop: StopRow | None
    tasks: list[TaskRow]


def _stop_row(stop_reason: object, reason: str) -> StopRow:
    stop = classify_stop(str(stop_reason) if stop_reason is not None else None, reason)
    return {"owner": stop.owner, "auto_recoverable": stop.auto_recoverable, "action": stop.action, "reason": None}


def evaluate_report(report: dict[str, object]) -> Summary:
    """Summarize one run-window report. A refused or empty window counts as zero delivered, with its stop classified."""
    raw_tasks = report.get("tasks")
    tasks = [task for task in raw_tasks if isinstance(task, dict)] if isinstance(raw_tasks, list) else []
    rows: list[TaskRow] = []
    for task in tasks:
        stop = _stop_row(task.get("stop_reason"), str(task.get("reason", "")))
        stored = task.get("stop")
        if isinstance(stored, dict):
            stop = {"owner": str(stored.get("owner")), "auto_recoverable": bool(stored.get("auto_recoverable")),
                    "action": str(stored.get("action")), "reason": None}
        delivered = task.get("outcome") == "done" and (bool(task.get("pr_url")) or task.get("landing") in _DELIVERED_LANDINGS)
        needed_a_person = task.get("outcome") != "done" and not (stop["owner"] == SYSTEM and stop["auto_recoverable"])
        rows.append({
            "task_id": str(task.get("task_id")),
            "delivered": delivered,
            "unaided": delivered and not needed_a_person,
            "outcome": task.get("outcome"),
            "stop_reason": task.get("stop_reason"),
            "owner": None if delivered else stop["owner"],
            "action": None if delivered else stop["action"],
            "pr_url": task.get("pr_url"),
        })
    window_stop: StopRow | None = None
    if report.get("refused") or (not rows and report.get("stop_reason")):
        reason = report.get("stop_reason")
        window_stop = _stop_row(reason or "REFUSED:preflight_failed", str(reason or ""))
        window_stop["reason"] = reason
    attempted = len(rows)
    delivered_count = sum(1 for row in rows if row["delivered"])
    unaided_count = sum(1 for row in rows if row["unaided"])
    return {
        "attempted": attempted,
        "delivered": delivered_count,
        "unaided": unaided_count,
        "delivery_rate": delivered_count / attempted if attempted else 0.0,
        "unaided_rate": unaided_count / attempted if attempted else 0.0,
        "window_stop": window_stop,
        "tasks": rows,
    }


_BOOTSTRAP = "import sys; from stagemesh.cli import main; sys.exit(main(sys.argv[1:]))"


def run_window_argv(project: Path, tasks: str, duration: str, report: Path) -> list[str]:
    """The same child-process entry the runner uses; the package has no __main__ module."""
    return [sys.executable, "-c", _BOOTSTRAP, "--project", str(project), "run-window", "--pr-only",
            "--tasks", tasks, "--duration", duration, "--report", str(report), "--no-progress"]


def append_history(path: Path, summary: Summary, *, label: str = "", runtime: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": time.time(), "label": label, "runtime": runtime, **{k: v for k, v in summary.items() if k != "tasks"},
             "task_ids": [row["task_id"] for row in summary["tasks"]]}
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def history_rates(path: Path, last: int = 10) -> list[float]:
    if not path.is_file():
        return []
    rates: list[float] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rates.append(float(json.loads(line)["delivery_rate"]))
        except (ValueError, KeyError, TypeError):
            continue
    return rates[-last:]


def format_summary(summary: Summary) -> str:
    head = (f"canary: {summary['delivered']}/{summary['attempted']} delivered, {summary['unaided']} unaided "
            f"(delivery {summary['delivery_rate']:.0%}, unaided {summary['unaided_rate']:.0%})")
    lines = [head]
    if summary["window_stop"]:
        stop = summary["window_stop"]
        lines.append(f"  window stopped: {stop['owner']}-owned: {stop['reason']} -> {stop['action']}")
    for row in summary["tasks"]:
        if row["delivered"]:
            lines.append(f"  {row['task_id']}: delivered{'' if row['unaided'] else ' (needed a person)'} {row['pr_url'] or ''}".rstrip())
        else:
            lines.append(f"  {row['task_id']}: {row['outcome']} [{row['owner']}] {row['stop_reason']} -> {row['action']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="canary", description="Measure real delivery: run a window, or read a report, and score it.")
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--tasks", help="Comma-separated task ids for the canary set (required unless --from-report)")
    parser.add_argument("--duration", default="45m")
    parser.add_argument("--from-report", type=Path, help="Score an existing run-window JSON report instead of running one")
    parser.add_argument("--history", type=Path, help="JSONL history file (default: <project>/.stagemesh/canary/history.jsonl)")
    parser.add_argument("--min-delivery", type=float, default=0.0, help="Exit 1 when the delivery rate is below this (0-1)")
    parser.add_argument("--label", default="")
    args = parser.parse_args(argv)
    history = args.history or args.project / ".stagemesh" / "canary" / "history.jsonl"
    if args.from_report is not None:
        report_path = args.from_report
    else:
        if not args.tasks:
            parser.error("--tasks is required unless --from-report is given")
        report_path = args.project / ".stagemesh" / "canary" / f"report-{int(time.time())}.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(run_window_argv(args.project, args.tasks, args.duration, report_path), check=False)
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"canary: no readable report at {report_path}: {exc}", file=sys.stderr)
        return 2
    summary = evaluate_report(report)
    append_history(history, summary, label=args.label)
    print(format_summary(summary))
    earlier = history_rates(history)[:-1]
    if earlier and summary["delivery_rate"] < min(earlier):
        print(f"  regression: delivery {summary['delivery_rate']:.0%} is below the lowest of the last {len(earlier)} runs ({min(earlier):.0%})")
    return 1 if summary["delivery_rate"] < args.min_delivery else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
