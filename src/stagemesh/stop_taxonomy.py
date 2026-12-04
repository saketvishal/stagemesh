"""Who must act when a task or window stops, and whether StageMesh recovers by itself.

Every stop reason maps to one owner:

* ``system``    StageMesh retries or refreshes on its own at the next window; nobody has to act;
* ``provider``  a provider CLI needs a login or quota to return; the owner can only fix that outside StageMesh;
* ``owner``     a product, approval or scope decision that only the project owner can make;
* ``engineer``  a StageMesh defect or an environment fault; automatic retry will not help.

The map is deliberately small and explicit. An unknown reason is ``engineer`` so that new stop reasons surface as a
visible gap instead of silently looking recoverable.
"""

from __future__ import annotations

from dataclasses import dataclass

SYSTEM, PROVIDER, OWNER, ENGINEER = "system", "provider", "owner", "engineer"


@dataclass(frozen=True)
class StopClassification:
    owner: str
    auto_recoverable: bool
    action: str

    def to_dict(self) -> dict[str, object]:
        return {"owner": self.owner, "auto_recoverable": self.auto_recoverable, "action": self.action}


_EXACT: dict[str, StopClassification] = {
    "DONE": StopClassification(SYSTEM, True, "none"),
    "MAX_STEPS": StopClassification(SYSTEM, True, "the next window resumes this task where it stopped"),
    "WAITING_FOR_CAPACITY": StopClassification(SYSTEM, True, "wait for the provider limit to reset; StageMesh retries then"),
    "NO_PROGRESS": StopClassification(SYSTEM, True, "StageMesh rests that provider and uses another at the next window"),
    "OPERATOR_STOP": StopClassification(OWNER, False, "you stopped the window; run it again when ready"),
    "REFUSED:provider_qualification": StopClassification(
        SYSTEM, True,
        "the next window requalifies the provider automatically; if it repeats run: stagemesh provider-acceptance --live --provider <name>",
    ),
    "REFUSED:workload_selection_changed": StopClassification(SYSTEM, True, "the queue changed after selection; the next window reselects"),
    "REFUSED:stage_dispatch": StopClassification(SYSTEM, True, "another stage owns this task; the next window retries"),
    "REFUSED:stage_dispatch_unavailable": StopClassification(SYSTEM, True, "the task lock was busy; the next window retries"),
    "REFUSED:stage_dispatch_ineligible": StopClassification(SYSTEM, True, "the task is no longer eligible; the next window reselects"),
    "REFUSED:active_execution": StopClassification(SYSTEM, True, "a live execution owns this task; wait for it to finish"),
    "REFUSED:approval_missing": StopClassification(
        OWNER, False, "review the frozen plan, then run: stagemesh approve-planning --task <id> (add --standing to cover later plans in scope)",
    ),
    "REFUSED:planning_gate": StopClassification(OWNER, False, "the plan challenge needs a decision or a revised spec; see the task reason"),
    "REFUSED:planning_execution": StopClassification(PROVIDER, False, "configure distinct authorized planning providers in .stagemesh/config.json"),
    "REFUSED:target_selection": StopClassification(OWNER, False, "the requested task is not selectable; check the task id and label"),
    "REFUSED:target_not_runnable": StopClassification(OWNER, False, "the requested task is not runnable; see its block reason"),
    "REFUSED:selection_scope": StopClassification(OWNER, False, "the saved label scope conflicts with the options given"),
    "REFUSED:invalid_max_steps": StopClassification(ENGINEER, False, "invalid --max-steps value"),
    "REFUSED:retained_stage_unavailable": StopClassification(SYSTEM, True, "the retained stage is not ready; the next window retries"),
    "REFUSED:no_eligible_task": StopClassification(OWNER, False, "no eligible task is open; approve or unblock a task, or see: stagemesh queue"),
    "REFUSED:preflight_failed": StopClassification(ENGINEER, False, "fix the failed preflight check named in the report, then rerun"),
    "BLOCKED": StopClassification(OWNER, False, "see the block kind: stagemesh task-doctor --task <id>"),
    "RUNNER_CRASH": StopClassification(ENGINEER, False, "the task runner crashed with a traceback; capture the stderr tail and report it"),
    "TARGET_ERROR": StopClassification(ENGINEER, False, "the target repository could not be used; run stagemesh doctor"),
    "CURRENT_PROBLEM": StopClassification(ENGINEER, False, "project health has current problems; run stagemesh doctor"),
    "STOP_CLEANUP_INCOMPLETE": StopClassification(ENGINEER, False, "cleanup after a stop was incomplete; run stagemesh sweep"),
    "STOP_MONITOR_FAILED": StopClassification(ENGINEER, False, "the stop monitor failed; run stagemesh doctor"),
}

_PROVIDER_TEXT = (
    ("quota_rate_limit", StopClassification(PROVIDER, True, "wait for the provider quota to reset; StageMesh retries after the cooldown")),
    ("authentication_failure", StopClassification(PROVIDER, False, "log in to the provider CLI, then run: stagemesh cooldown clear <provider>")),
    ("provider_unavailable", StopClassification(PROVIDER, False, "install the provider CLI or fix PATH, then run: stagemesh cooldown clear <provider>")),
)


def classify_stop(stop_reason: str | None, message: str = "") -> StopClassification:
    """Classify a window or task stop reason; unknown reasons are engineer-owned so the gap is visible."""
    reason = (stop_reason or "").strip()
    if reason in _EXACT:
        return _EXACT[reason]
    haystack = f"{reason} {message}".lower()
    for marker, classification in _PROVIDER_TEXT:
        if marker in haystack:
            return classification
    if reason.startswith("REFUSED:"):
        return StopClassification(ENGINEER, False, f"unclassified refusal {reason}; add it to stop_taxonomy")
    return StopClassification(ENGINEER, False, f"unclassified stop {reason or 'none'}; add it to stop_taxonomy")
