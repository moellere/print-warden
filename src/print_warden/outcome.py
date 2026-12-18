"""How a print really ended, from the person who saw it.

Klipper knows whether a print completed, not whether it is any good, and a cancelled print says nothing about why.
After every print the phone gets the end photo with **Good** / **Failed**; Failed asks for the reason over two pages
(phones show three buttons). The label lands on the job (`outcome`, `outcome_reason`, who, when); stats and the
"this failed before" warning on `submit_job` read labels first and fall back to how the job ended.

Action ids are `PRINT_WARDEN_OUTCOME_<job id>:<choice>`. A label is a record, not an action: nothing on the printer
changes, so the chat tool `label_print` may set one too.

A print that stopped with a Klipper error already says why (`failures`): its prompt leads with the cause and offers
**Reprint** (`PRINT_WARDEN_REPRINT_<job id>`: the same gcode queued again, started by tap like any job) and the
reasons. A failure labelled by hand is followed by the Reprint offer.

A finished print still unlabelled `FOLLOWUP_AFTER_S` later gets one follow-up with the same buttons (`due_followups`),
outside quiet hours; prints older than `FOLLOWUP_WITHIN_S` are left alone, so a new install does not ask about its
whole history. Calibration towers and fault tests are not asked about.
"""

from __future__ import annotations

from typing import Any

FOLLOWUP_AFTER_S = 12 * 3600
FOLLOWUP_WITHIN_S = 48 * 3600
REASONS = ("adhesion", "spaghetti", "layer_shift", "under_extrusion", "other")
CHOICES = ("good", "failed", "more", *REASONS)
Action = tuple[str, str]


def _action(job_id: str, choice: str, label: str) -> Action:
    return (f"PRINT_WARDEN_OUTCOME_{job_id}:{choice}", label)


def tag(job_id: str) -> str:
    return f"print_warden_outcome_{job_id}"


def reprint(job_id: str) -> Action:
    return (f"PRINT_WARDEN_REPRINT_{job_id}", "Reprint")


def first(job_id: str, completed: bool, known_error: bool = False) -> list[Action]:
    """Good / Failed after a completed print; Reprint and the reasons after a Klipper error whose cause is known;
    straight to the reasons when it was cancelled or the error is unknown."""
    if completed:
        return [_action(job_id, "good", "Good"), _action(job_id, "failed", "Failed")]
    if known_error:
        return [reprint(job_id), _action(job_id, "failed", "Another cause…")]
    return reasons(job_id, 1)


def reasons(job_id: str, page: int) -> list[Action]:
    if page == 1:
        return [
            _action(job_id, "adhesion", "Adhesion"),
            _action(job_id, "spaghetti", "Spaghetti"),
            _action(job_id, "more", "More…"),
        ]
    return [
        _action(job_id, "layer_shift", "Layer shift"),
        _action(job_id, "under_extrusion", "Under-extrusion"),
        _action(job_id, "other", "Other"),
    ]


def parse(payload: str) -> tuple[str, str]:
    """`<job id>:<choice>` from an action id's tail."""
    job_id, _, choice = payload.partition(":")
    if not job_id or choice not in CHOICES:
        raise ValueError(f"bad outcome action {payload!r}")
    return job_id, choice


def label(outcome: str, reason: str | None) -> dict[str, Any]:
    """The job fields for a label; raises on anything but good, or failed with a known reason (or none)."""
    if outcome == "good" and reason is None:
        return {"outcome": "good", "outcome_reason": None}
    if outcome == "failed" and (reason is None or reason in REASONS):
        return {"outcome": "failed", "outcome_reason": reason}
    raise ValueError(
        f"outcome must be 'good', or 'failed' with a reason from {REASONS}; got {outcome!r}/{reason!r}"
    )


def failed(job: dict[str, Any]) -> bool:
    """A label wins over how the job ended (a completed print can still be a failure)."""
    if job.get("outcome"):
        return bool(job["outcome"] == "failed")
    return bool(job.get("state") == "failed")


def reason(job: dict[str, Any]) -> str:
    if job.get("outcome") == "failed" and job.get("outcome_reason"):
        return str(job["outcome_reason"])
    if job.get("failure_cause"):
        return str(job["failure_cause"])
    if job.get("outcome") == "failed":
        return "unlabelled"
    return error_reason(job.get("error"))


def error_reason(error: str | None) -> str:
    """A cause from how an unlabelled job ended, not the note that recorded it: `cancelled while the warden was away
    (history)` and `Cancelled warden/x.gcode after 0.0 h` are both `cancelled`."""
    low = (error or "").lower()
    if "cancel" in low:
        return "cancelled"
    if "shutdown" in low:
        return "klippy_shutdown"
    if "outcome unknown" in low or not low:
        return "unknown"
    if low.startswith("error"):
        return "print_error"
    return (error or "").split(":")[0][:60]


def due_followups(
    jobs: list[dict[str, Any]], asked: set[str], now: float
) -> list[dict[str, Any]]:
    """Finished prints with no label, finished between FOLLOWUP_WITHIN_S and FOLLOWUP_AFTER_S ago, not yet followed up."""
    return [
        j
        for j in jobs
        if j.get("state") in ("done", "failed")
        and not j.get("outcome")
        and not j.get("calibration")
        and j["id"] not in asked
        and now - FOLLOWUP_WITHIN_S
        <= (j.get("finished_at") or 0)
        <= now - FOLLOWUP_AFTER_S
    ]
