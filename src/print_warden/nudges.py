"""Nudges for work that waits on a person who has forgotten it. Pure; the server runs them hourly, outside quiet hours.

- **A bed left occupied with a job waiting:** the queue cannot offer its next job until someone says the bed is
  clear. Once the bed has been occupied `BED_AFTER_S` with no print running and a job queued, the phone gets the
  **Bed cleared** prompt again, at most once every `BED_EVERY_S`. With no job waiting nothing is sent: an occupied
  bed that blocks nothing is not worth a reminder.
- **A job queued for a week:** each job still queued `STALE_AFTER_S` after it was created is asked about once, with
  **Skip** (undoable from the inbox). Ignoring the prompt keeps it queued.
- **A bed nobody has marked:** a printer whose bed ledger reads `unknown` (never marked clear or occupied, e.g. a
  printer added since the last print) and that is not printing is asked once whether the bed is clear, with **Bed
  cleared**. Ignoring it leaves the bed unknown: the warden never decides for itself.
- **A printer that stays down:** Klipper not ready (shut down, disconnected, or Moonraker unreachable) for
  `DOWN_AFTER_S` is raised again at most once every `DOWN_EVERY_S`, with the cause and, for a shutdown with nothing
  printing, the **Restart firmware** button. `down_since` reads when it went down from the event log.
- **A cold room that has warmed:** a printer shut down as `cold_room` with a `room_sensor` is asked once, per
  shutdown, whether to restart once the room reads `WARM_MARGIN_C` above the heater's min_temp (`warm_enough`).
"""

from __future__ import annotations

from typing import Any

BED_AFTER_S = 12 * 3600
BED_EVERY_S = 24 * 3600
STALE_AFTER_S = 7 * 86400
DOWN_AFTER_S = 12 * 3600
DOWN_EVERY_S = 24 * 3600
WARM_MARGIN_C = 3.0
DOWN_KINDS = ("klippy_shutdown", "klippy_disconnected", "moonraker_unreachable")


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


def unknown_bed_ask_due(bed: dict[str, Any], printing: bool, asked: bool) -> bool:
    return bed.get("state") == "unknown" and not printing and not asked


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


def down_since(events: list[dict[str, Any]]) -> float | None:
    """When the printer went down: the oldest down event after Klipper was last ready (or printing) (`events` newest first)."""
    since = None
    for ev in events:
        if ev["kind"] in ("klippy_ready", "print_started"):
            break
        if ev["kind"] in DOWN_KINDS:
            since = ev["ts"]
    return since


def down_reminder_due(since: float | None, last_sent: float | None, now: float) -> bool:
    return (
        since is not None
        and now - since >= DOWN_AFTER_S
        and (last_sent is None or last_sent < since or now - last_sent >= DOWN_EVERY_S)
    )


def celsius(state: str | None, unit: str | None) -> float | None:
    """A temperature sensor's reading in °C (Home Assistant reports °F where the house is set to it)."""
    try:
        v = float(state or "")
    except ValueError:
        return None
    return round((v - 32) * 5 / 9, 1) if (unit or "").upper().endswith("F") else v


def warm_enough(room_c: float | None, min_temp: float | None) -> bool:
    return (
        room_c is not None
        and min_temp is not None
        and room_c >= min_temp + WARM_MARGIN_C
    )
