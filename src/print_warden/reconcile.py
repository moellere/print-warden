"""Restart recovery: decide what became of a job the warden lost track of, from Moonraker's live status and print
history. Pure function; the watcher applies the verdict through the job ledger's transition table."""

from __future__ import annotations

from typing import Any

HISTORY_DONE = {"completed"}
HISTORY_FAILED = {
    "cancelled",
    "error",
    "klippy_shutdown",
    "klippy_disconnect",
    "interrupted",
    "server_exit",
}
PENDING = ("staged", "awaiting_approval", "approved")


def decide(
    job: dict[str, Any],
    status: dict[str, Any],
    history: list[dict[str, Any]],
    skew: float = 0.0,
) -> tuple[str, str, float | None, float | None] | None:
    """Return (new_state, note, filament_used_mm, print_duration_s) or None when the job's state still holds. `skew`
    is the printer host's clock minus the warden's: history carries the printer's."""
    remote = job.get("remote_name") or ""
    on_printer = status.get("filename") == remote and status.get("state") in (
        "printing",
        "paused",
    )
    if job["state"] in PENDING:
        if on_printer:
            return "printing", "found printing after warden restart", None, None
        if job["state"] == "approved":
            return "staged", "warden restarted mid-start; approve again", None, None
        return None
    if job["state"] != "printing" or on_printer:
        return None
    started = (job.get("started_at") or 0) + skew
    for h in history:
        if h.get("filename") != remote or (h.get("start_time") or 0) < started - 120:
            continue
        st = h.get("status")
        used, dur = h.get("filament_used"), h.get("print_duration")
        if st in HISTORY_DONE:
            return "done", "completed while the warden was away (history)", used, dur
        if st in HISTORY_FAILED:
            return "failed", f"{st} while the warden was away (history)", used, dur
        return None
    return (
        "failed",
        "outcome unknown: not printing and not in Moonraker history",
        None,
        None,
    )


def uncounted(
    jobs: list[dict[str, Any]], history: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], float, float | None]]:
    """(job, filament_used_mm, print_duration_s) for the jobs whose print in Moonraker's history did use filament."""
    out = []
    for j in jobs:
        rows = [h for h in history if _same_print(j, h)]
        if not rows:
            continue
        h = min(rows, key=lambda h: _apart(j, h))
        if h.get("status") in HISTORY_FAILED and (h.get("filament_used") or 0) > 0:
            out.append((j, float(h["filament_used"]), h.get("print_duration")))
    return out


def _apart(job: dict[str, Any], row: dict[str, Any]) -> float:
    return abs(float(row.get("start_time") or 0) - float(job["started_at"]))


def _same_print(job: dict[str, Any], row: dict[str, Any]) -> bool:
    """Same file, and started within two minutes; or, as the printer's clock may have been off, within a day and as
    long from start to end."""
    if row.get("filename") != job.get("remote_name"):
        return False
    if _apart(job, row) <= 120:
        return True
    ran = float(job.get("finished_at") or 0) - float(job["started_at"])
    total = float(row.get("total_duration") or 0)
    return total > 0 and abs(total - ran) <= 30 and _apart(job, row) <= 86400
