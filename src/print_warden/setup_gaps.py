"""The Setup checklist: what the warden could do but is not configured to, each with the line that switches it on.

Pure over the config and a few facts the server reads (unpriced spools, printers that have shut down in a cold
room). The Health page shows it as one card and `print-warden check` prints the config-only part; neither writes
printers.yaml. An empty list means nothing is missing.

- **Maintenance:** a printer with no `maintenance` block gets no reminders (`upkeep.starter_block`).
- **Energy:** a printer with neither `power_entity` nor `print_w` has no kWh; kWh with no `energy.price_per_kwh` or
  `price_entity` has no energy cost.
- **Spools:** with Spoolman, no `upkeep.weigh_every_days` means no weigh-ins; a spool with no price leaves its
  prints without a cost.
- **Room sensor:** a printer that has shut down in a cold room and has no `room_sensor` cannot say how cold the room
  is or offer the restart when it warms.
"""

from __future__ import annotations

from typing import Any

from . import upkeep
from .config import Config


def gaps(
    cfg: Config,
    unpriced: list[str] | None = None,
    cold: set[str] | None = None,
) -> list[dict[str, str]]:
    """[{item, why, fix}] in a fixed order. `unpriced` names spools with no price; `cold` the printers with a
    cold-room shutdown on record."""
    out: list[dict[str, str]] = []

    def add(item: str, why: str, fix: str) -> None:
        out.append({"item": item, "why": why, "fix": fix})

    metered = False
    for n, p in sorted(cfg.printers.items()):
        if not p.maintenance:
            add(f"{n} maintenance", "no maintenance reminders", upkeep.starter_block())
        if p.power_entity or p.print_w:
            metered = True
        else:
            add(
                f"{n} power",
                "prints have no kWh or energy cost",
                "print_w: 150  # mean watts while printing; idle_w optional, or power_entity: sensor.<plug>_power",
            )
        if n in (cold or set()) and not p.room_sensor:
            add(
                f"{n} room sensor",
                "cold-room shutdowns cannot say how cold it is or offer the restart when it warms",
                "room_sensor: sensor.<room>_temperature",
            )
    en = cfg.energy
    if metered and en.price_per_kwh is None and not en.price_entity:
        add(
            "energy price",
            "kWh is counted but has no cost",
            "energy: {price_per_kwh: 0.15}  # or price_entity: sensor.<tariff>",
        )
    if cfg.spoolman_url and not cfg.upkeep.weigh_every_days:
        add(
            "spool weigh-ins",
            "drift in the counted grams goes unnoticed",
            "upkeep: {weigh_every_days: 30}",
        )
    if unpriced:
        add(
            "spool prices",
            f"{', '.join(unpriced)}: prints on them have no cost",
            "Spools tab → Set a spool's price (or price_spool from chat)",
        )
    return out


def as_rows(found: list[dict[str, Any]]) -> list[str]:
    """One line per gap, for the command line."""
    return [f"{g['item']}: {g['why']}; {g['fix']}" for g in found]
