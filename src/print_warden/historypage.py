"""`/history`: the prints of the last `days`, newest first, filtered by printer and outcome, with a summary on top.

Each print: name, printer, material and quality, when, how long, grams, cost and kWh, how it ended (the label, or
the state when unlabelled), the Klipper failure cause, the slicer preview, the timelapse and the model's page. For a
signed-in operator, an unlabelled finished print has the outcome buttons (Good, or Failed with a reason) and every
finished print a Reprint, which queues the same gcode; it starts only on a tap like any job. Fault tests are left
out, as they are from the stats.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from . import nav, outcome
from .status import CSS

OUTCOMES = ("all", "good", "failed", "unlabelled")


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _dur(s: float | None) -> str:
    if not s:
        return "–"
    m = int(float(s) // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def ended(j: dict[str, Any]) -> str:
    """good / failed / unlabelled, for the filter and the badge."""
    if j.get("outcome"):
        return str(j["outcome"])
    return "unlabelled" if j["state"] in ("done", "failed") else str(j["state"])


def keep(j: dict[str, Any], printer: str | None, which: str) -> bool:
    if printer and j["printer"] != printer:
        return False
    return which == "all" or ended(j) == which


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    done = [j for j in rows if j["state"] in ("done", "failed")]
    per: dict[str, list[int]] = {}
    for j in done:
        good, total = per.setdefault(j["printer"], [0, 0])
        per[j["printer"]] = [good + (ended(j) != "failed"), total + 1]
    causes: dict[str, int] = {}
    for j in done:
        if j.get("failure_cause"):
            causes[j["failure_cause"]] = causes.get(j["failure_cause"], 0) + 1
    return {
        "prints": len(done),
        "failed": sum(ended(j) == "failed" for j in done),
        "hours": sum(float(j.get("print_duration_s") or 0) for j in done) / 3600,
        "grams": sum(float(j.get("grams_used") or 0) for j in done),
        "per_printer": per,
        "causes": sorted(causes.items(), key=lambda kv: -kv[1])[:3],
    }


def _actions(j: dict[str, Any], csrf: str) -> str:
    if j["state"] not in ("done", "failed"):
        return ""
    hidden = f'<input type="hidden" name="csrf" value="{_e(csrf)}"><input type="hidden" name="job_id" value="{_e(j["id"])}">'
    label = ""
    if not j.get("outcome"):
        label = (
            '<form class="act q" method="post" action="/history" style="margin:4px 0 0">'
            + hidden
            + '<button name="action" value="good">Good</button> '
            + "".join(
                f'<button name="action" value="{r}">Failed: {_e(r.replace("_", " "))}</button> '
                for r in outcome.REASONS
            )
            + "</form>"
        )
    return (
        label
        + '<form class="act q" method="post" action="/history" style="margin:4px 0 0">'
        + hidden
        + '<button name="action" value="reprint">Reprint</button></form>'
    )


def _card(j: dict[str, Any], csrf: str | None, operator: bool) -> str:
    when = datetime.fromtimestamp(j.get("finished_at") or j["created"]).astimezone()
    end = ended(j)
    cls = {"good": "ok", "failed": "bad", "unlabelled": "warn"}.get(end, "")
    label = end + (
        f": {j['outcome_reason'].replace('_', ' ')}" if j.get("outcome_reason") else ""
    )
    facts = " · ".join(
        x
        for x in (
            f"{_e(j.get('material'))} {_e(j.get('quality') or '')}".strip(),
            _dur(j.get("print_duration_s")),
            f"{float(j['grams_used']):.0f} g" if j.get("grams_used") else "",
            f"{float(j['cost']):.2f}" if j.get("cost") else "",
            (
                f"~{float(j['energy_kwh']):.2f} kWh (estimate)"
                if j.get("energy_estimated")
                else f"{float(j['energy_kwh']):.2f} kWh"
            )
            if j.get("energy_kwh")
            else "",
        )
        if x
    )
    links = " · ".join(
        x
        for x in (
            f'<a href="{_e(j["timelapse_url"])}">timelapse</a>'
            if j.get("timelapse_url")
            else "",
            f'<a href="{_e(j["source_url"])}" rel="noopener">model page</a>'
            if j.get("source_url")
            else "",
        )
        if x
    )
    cause = (
        f'<p class="bad">{_e(str(j["failure_cause"]).replace("_", " "))}: {_e(j.get("failure_detail") or "")}</p>'
        if j.get("failure_cause")
        else ""
    )
    img = (
        f'<img src="{_e(j["preview_url"])}" alt="preview" loading="lazy" style="max-width:120px;float:right;margin:0 0 6px 8px">'
        if j.get("preview_url")
        else ""
    )
    return (
        f'<section class="card">{img}<h2>{_e(j["name"])} <span class="{cls}">{_e(label)}</span></h2>'
        f'<p class="mute">{_e(j["printer"])} · {when:%a %d %b %H:%M}</p><p>{facts}</p>{cause}'
        + (f"<p>{links}</p>" if links else "")
        + (_actions(j, csrf) if operator and csrf else "")
        + "</section>"
    )


def render(
    rows: list[dict[str, Any]],
    printers: list[str],
    printer: str | None,
    which: str,
    days: int,
    csrf: str | None = None,
    token: str | None = None,
    operator: bool = False,
    inbox_count: int | None = None,
    message: str | None = None,
    error: str | None = None,
) -> str:
    """`rows`: public jobs (with preview_url / timelapse_url), newest first, fault tests already left out."""
    shown = [j for j in rows if keep(j, printer, which)]
    s = summary([j for j in rows if not printer or j["printer"] == printer])

    def link(**kw: Any) -> str:
        q = {"printer": printer or "", "outcome": which, "days": days, **kw}
        if token:
            q["token"] = token
        return "/history?" + urlencode(
            {k: v for k, v in q.items() if v not in ("", None)}
        )

    def chip(label: str, on: bool, href: str) -> str:
        return (
            f'<a href="{_e(href)}"'
            + (' class="on"' if on else "")
            + f">{_e(label)}</a>"
        )

    filters = (
        '<nav class="tabs">'
        + chip("all printers", not printer, link(printer=""))
        + "".join(chip(p, printer == p, link(printer=p)) for p in printers)
        + '</nav><nav class="tabs">'
        + "".join(chip(o, which == o, link(outcome=o)) for o in OUTCOMES)
        + "</nav>"
    )
    rates = ", ".join(f"{p} {g}/{t}" for p, (g, t) in sorted(s["per_printer"].items()))
    head = (
        f'<section class="card"><p>{s["prints"]} print(s) in {days} days, {s["failed"]} failed · '
        f"{s['hours']:.1f} h · {s['grams']:.0f} g</p>"
        + (f'<p class="mute">Good per printer: {_e(rates)}</p>' if rates else "")
        + (
            '<p class="mute">Commonest Klipper errors: '
            + _e(", ".join(f"{c.replace('_', ' ')} ({n})" for c, n in s["causes"]))
            + "</p>"
            if s["causes"]
            else ""
        )
        + "</section>"
    )
    notes = (f'<p class="ok">{_e(message)}</p>' if message else "") + (
        f'<p class="bad">{_e(error)}</p>' if error else ""
    )
    cards = (
        "".join(_card(j, csrf, operator) for j in shown)
        or '<section class="card mute">No prints match.</section>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>History · print-warden</title>'
        f"<style>{CSS}{nav.CSS}main>section.card{{margin-bottom:12px}}form.act.q button{{padding:3px 8px;"
        "font-size:13px;background:var(--line);color:var(--ink)}</style></head><body><main>"
        + nav.bar("history", token, inbox_count)
        + "<h1>History</h1>"
        + filters
        + notes
        + head
        + cards
        + "</main></body></html>"
    )
