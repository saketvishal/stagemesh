from __future__ import annotations

import json

from stagemesh.canary import append_history, evaluate_report, history_rates, main, run_window_argv


def _task(task_id, outcome, **extra):
    return {"task_id": task_id, "outcome": outcome, **extra}


def test_delivery_rate_counts_only_attempted_tasks() -> None:
    report = {"tasks": [
        _task("1", "done", pr_url="https://x/pr/1", landing="pr_opened", stop_reason="DONE"),
        _task("2", "blocked", stop_reason="REFUSED:approval_missing", reason="needs approval"),
        _task("3", "open", stop_reason="REFUSED:provider_qualification"),
        _task("4", "done", landing="pr_failed", stop_reason="DONE"),
        _task("5", "skipped"),
        _task("6", "not_started"),
    ]}
    summary = evaluate_report(report)
    assert (summary["attempted"], summary["delivered"]) == (4, 1)
    by_id = {row["task_id"]: row for row in summary["tasks"]}
    assert by_id["2"]["owner"] == "owner" and "approve-planning" in by_id["2"]["action"]
    assert by_id["3"]["owner"] == "system"
    assert by_id["4"]["delivered"] is False
    assert summary["delivery_rate"] == 0.25


def test_a_refused_window_scores_zero_with_its_classified_stop() -> None:
    summary = evaluate_report({"refused": True, "stop_reason": "REFUSED:preflight_failed", "tasks": []})
    assert summary["delivered"] == 0 and summary["window_stop"]["owner"] == "engineer"


def test_history_and_exit_code(tmp_path) -> None:
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"tasks": [_task("1", "done", pr_url="u", stop_reason="DONE")]}), encoding="utf-8")
    history = tmp_path / "h.jsonl"
    assert main(["--from-report", str(report), "--history", str(history), "--min-delivery", "0.5"]) == 0
    report.write_text(json.dumps({"tasks": [_task("1", "blocked", stop_reason="RUNNER_CRASH")]}), encoding="utf-8")
    assert main(["--from-report", str(report), "--history", str(history), "--min-delivery", "0.5"]) == 1
    assert history_rates(history) == [1.0, 0.0]
    append_history(history, evaluate_report({"tasks": []}))
    assert main(["--from-report", str(tmp_path / "missing.json"), "--history", str(history)]) == 2


def test_the_launcher_uses_the_bootstrap_entry_and_the_pr_only_window(tmp_path) -> None:
    argv = run_window_argv(tmp_path, "1,2", "30m", tmp_path / "r.json")
    assert argv[1] == "-c" and "stagemesh.cli" in argv[2] and "-m" not in argv
    assert argv[argv.index("run-window") + 1] == "--pr-only" and argv[argv.index("--tasks") + 1] == "1,2"
