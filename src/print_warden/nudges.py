"""Nudges for work that waits on a person who has forgotten it. Pure; the server runs them hourly, outside quiet hours.

- **A bed left occupied with a job waiting:** the queue cannot offer its next job until someone says the bed is
  clear. Once the bed has been occupied `BED_AFTER_S` with no print running and a job queued, the phone gets the
  **Bed cleared** prompt again, at most once every `BED_EVERY_S`. With no job waiting nothing is sent: an occupied
  bed that blocks nothing is not worth a reminder.
- **A job queued for a week:** each job still queued `STALE_AFTER_S` after it was created is asked about once, with
  **Skip** (undoable from the inbox). Ignoring the prompt keeps it queued.
"""

from __future__ import annotations

from typing import Any

BED_AFTER_S = 12 * 3600
BED_EVERY_S = 24 * 3600
STALE_AFTER_S = 7 * 86400


def bed_reminder_due(
    bed: dict[str, Any],
    printing: bool,
    queued: int,
    last_sent: float | None,
    now: float,
) -> bool:
    """`bed` is the ledger's {state, since}; `last_sent` when this printer's reminder last went out."""
    since = bed.get("since")
    return (
        bed.get("state") == "occupied"
        and since is not None
        and not printing
        and queued > 0
        and now - since >= BED_AFTER_S
        and (last_sent is None or now - last_sent >= BED_EVERY_S)
    )


def stale_jobs(
    queued: list[dict[str, Any]], asked: set[str], now: float
) -> list[dict[str, Any]]:
    """Queued jobs older than STALE_AFTER_S not yet asked about."""
    return [
        j
        for j in queued
        if j["id"] not in asked
        and j.get("created") is not None
        and now - j["created"] >= STALE_AFTER_S
    ]


def ago(seconds: float) -> str:
    """`11 d`, `14 h` or `35 min`."""
    if seconds >= 2 * 86400:
        return f"{seconds / 86400:.0f} d"
    if seconds >= 3600:
        return f"{seconds / 3600:.0f} h"
    return f"{max(seconds, 0) / 60:.0f} min"
