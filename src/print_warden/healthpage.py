"""`/health`: the warden's health for a person, where `/healthz` is the same facts for a monitor.

One card per printer: connection and how fresh its last update is (amber after `STALE_S`, red when Moonraker is
gone), Klipper's state, what it is doing, the last shutdown Klipper has not recovered from (cause and hint), the
printer-health findings from the hourly check, maintenance due, and the last finished print. Then one card for the
warden: Home Assistant, Spoolman, Obico, sign-in, free storage and the version. It only reads; the raw `/healthz`
JSON is linked at the top.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from . import nav
from .status import CSS
from .upkeep_checks import SKEW_WARN_S

STALE_S = 30
LOW_DISK_GB = 2.0
PAGE_CSS = """
.card{min-width:0}.card.wide{grid-column:1/-1}
td:first-child{width:32%;padding-right:10px}
td.r{white-space:normal;overflow-wrap:anywhere;text-align:left}
code{white-space:pre-wrap;overflow-wrap:anywhere}
"""
"""The shared table style keeps values on one line (short durations on Status); the hints, commands and notes here
are sentences, so they wrap inside their card."""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _ago(s: float | None) -> str:
    if s is None:
        return "never"
    s = float(s)
    if s < 90:
        return f"{s:.0f} s ago"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 172800:
        return f"{s / 3600:.0f} h ago"
    return f"{s / 86400:.0f} days ago"


def _row(label: str, value: str, cls: str = "") -> str:
    return f'<tr><td>{_e(label)}</td><td class="r {cls}">{value}</td></tr>'


def _printer(name: str, p: dict[str, Any], now: float) -> str:
    rows = []
    upd = p.get("last_update_s_ago")
    if not p.get("connected"):
        rows.append(_row("Moonraker", "not connected", "bad"))
    else:
        cls = "warn" if upd is not None and upd > STALE_S else "ok"
        rows.append(_row("Moonraker", f"connected, updated {_e(_ago(upd))}", cls))
    skew = p.get("clock_skew_s")
    if skew is not None:
        off = abs(float(skew))
        if off > SKEW_WARN_S:
            rows.append(
                _row(
                    "Clock",
                    f"{off:.0f} s {'ahead of' if skew > 0 else 'behind'} the warden: keep the printer host on NTP",
                    "warn",
                )
            )
        else:
            rows.append(_row("Clock", "in step with the warden", "ok"))
    klippy = p.get("klippy")
    rows.append(
        _row("Klipper", _e(klippy or "unknown"), "ok" if klippy == "ready" else "bad")
    )
    if p.get("activity"):
        rows.append(_row("Doing", _e(p["activity"])))
    sd = p.get("last_shutdown")
    if sd:
        rows.append(
            _row(
                "Last shutdown",
                f"{_e(str(sd['cause']).replace('_', ' '))}, {_e(_ago(sd.get('s_ago')))}<br>"
                f'<span class="mute">{_e(sd.get("hint"))}</span>',
                "" if sd.get("expected") else "bad",
            )
        )
    for f in p.get("findings") or []:
        rows.append(
            _row(
                str(f.get("kind", "")).replace("_", " "),
                _e(f.get("detail") or f.get("message") or ""),
                "warn",
            )
        )
    due = p.get("maintenance_due") or []
    if p.get("maintenance_items") == 0:
        rows.append(
            _row(
                "Maintenance",
                "none set up, so no reminders: <code>print-warden check</code> prints a starter block",
                "warn",
            )
        )
    else:
        rows.append(
            _row(
                "Maintenance",
                _e(", ".join(due)) if due else "nothing due",
                "warn" if due else "",
            )
        )
    cooled = p.get("cooled_by")
    if cooled:
        after = "an error" if cooled.get("kind") == "print_error" else "a cancel"
        rows.append(
            _row(
                "Last cool-down",
                f"by {_e(cooled['by'])} after {after}, {_e(_ago(now - float(cooled['at'])))}",
            )
        )
    if p.get("cool_after"):
        err, can = p["cool_after"]
        rows.append(
            _row("Cools after", f"{err:g} s (error) · {can:g} s (cancel)", "mute")
        )
    tl = p.get("timelapse")
    if tl:
        layers = f" for {tl['layers']} layers" if tl.get("layers") else ""
        rows.append(
            _row(
                "Last timelapse",
                f"{_e(tl['frames'])} frame(s){_e(layers)}, {_e(_ago(now - float(tl['at'])))}"
                + "".join(
                    f'<br><span class="mute">{_e(w)}</span>'
                    for w in tl.get("problems") or []
                ),
                "warn" if tl.get("problems") else "",
            )
        )
    if p.get("power_device"):
        rows.append(_row("Power device", _e(p["power_device"])))
    last = p.get("last_print")
    if last:
        when = _ago(now - last["finished_at"]) if last.get("finished_at") else ""
        rows.append(
            _row(
                "Last print",
                f"{_e(last['name'])} · {_e(last['state'])} · {_e(when)}",
                "bad" if last["state"] == "failed" else "",
            )
        )
    o = p.get("outcomes_7d") or {}
    if o:
        rows.append(
            _row(
                "Last 7 days",
                _e(
                    ", ".join(
                        f"{v} print(s)" if k == "prints" else f"{v} {k}"
                        for k, v in sorted(o.items(), key=lambda kv: kv[0] != "prints")
                    )
                ),
            )
        )
    return f'<section class="card"><h2>{_e(name)}</h2><table>{"".join(rows)}</table></section>'


def _services(s: dict[str, Any]) -> str:
    rows = []
    for name, (ok, detail) in s.get("checks", {}).items():
        cls = "ok" if ok is True else ("bad" if ok is False else "mute")
        rows.append(_row(name, _e(detail), cls))
    if s.get("unpriced"):
        rows.append(
            _row(
                "Spool prices",
                f"{_e(', '.join(s['unpriced']))}: no price, so prints on them have no cost. "
                "Set one on the Spools tab.",
                "warn",
            )
        )
    disk = s.get("free_gb")
    if disk is not None:
        rows.append(
            _row("Storage", f"{disk:.1f} GB free", "warn" if disk < LOW_DISK_GB else "")
        )
    if s.get("update"):
        rows.append(
            _row(
                "Version",
                f"{_e(s.get('version'))} · <b>{_e(s.get('latest'))} is out</b><br>"
                f'<code class="mute">{_e(s["update"])}</code>'
                + "".join(
                    f"<br><b>{_e(n['version'])}:</b> {_e(n['notes'])}"
                    for n in s.get("upgrade_notes") or []
                ),
                "warn",
            )
        )
    else:
        latest = f" (newest {_e(s['latest'])})" if s.get("latest") else ""
        rows.append(_row("Version", _e(s.get("version")) + latest))
    return (
        f'<section class="card"><h2>Warden</h2><table>{"".join(rows)}</table></section>'
    )


def _setup(gaps: list[dict[str, str]]) -> str:
    """The Setup checklist: what is not configured, each with the line to paste. Nothing when all is set up."""
    if not gaps:
        return ""
    rows = "".join(
        _row(
            g["item"],
            f'{_e(g["why"])}<br><code class="mute">{_e(g["fix"])}</code>',
            "warn",
        )
        for g in gaps
    )
    return (
        '<section class="card wide"><h2>Setup</h2>'
        '<p class="mute">Not configured yet; the line goes in printers.yaml (or where it says), then restart.</p>'
        f"<table>{rows}</table></section>"
    )


def render(
    data: dict[str, Any],
    services: dict[str, Any],
    token: str | None = None,
    inbox_count: int | None = None,
    now: datetime | None = None,
) -> str:
    """`data` is the health report with each printer's `activity`, `findings`, `last_print` and `power_device`."""
    t = now or datetime.now().astimezone()
    raw = "/healthz"
    cards = "".join(
        _printer(n, p, t.timestamp()) for n, p in sorted(data["printers"].items())
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="30"><title>Health · print-warden</title>'
        f"<style>{CSS}{nav.CSS}{PAGE_CSS}</style></head><body><main>"
        + nav.bar("health", token, inbox_count)
        + f'<h1>Health <span class="mute">{t:%H:%M} · <a href="{raw}">raw JSON</a></span></h1>'
        + (
            '<p class="ok">Every printer is connected.</p>'
            if data.get("ok")
            else '<p class="bad">A printer is not connected.</p>'
        )
        + f'<div class="grid">{cards}{_services(services)}{_setup(data.get("setup") or [])}</div></main></body></html>'
    )
