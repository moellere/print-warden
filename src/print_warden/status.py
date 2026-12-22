"""`/status`: one read-only page for the whole warden, behind the same token as `/mcp`.

Per printer: state, progress and finish time, bed, the queue with estimates, the latest snapshot and maintenance
that is due; then filament that needs reordering or drying. It refreshes itself every 30 s. One thing on the page
acts: a printer whose bed is occupied and that is not printing has a **Bed cleared** button. It is the phone's tap
from a browser, posting the form's CSRF token from this page's own origin. Starts and cancels stay on the phone.
Every value is escaped. Snapshots load from `/files`, which
is open (as for notification images), so the token never lands in an image URL.
"""

from __future__ import annotations

import html
import time
from datetime import datetime
from typing import Any
from urllib.parse import quote

from . import nav, nudges, phase

CSS = """
:root{--link:#1f5fbf;--bg:#f6f6f4;--card:#fff;--ink:#1d1d1b;--mute:#6b6b66;--line:#e2e2dd;--ok:#2f7d4f;--warn:#b26b00;--bad:#b3261e}
@media (prefers-color-scheme:dark){:root{--link:#8ab4f8;--bg:#161615;--card:#21211f;--ink:#ecece8;--mute:#9a9a94;--line:#33332f}}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:4px 0 16px}h2{font-size:16px;margin:0 0 8px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
a{color:var(--link)}.mute{color:var(--mute)}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
img{width:100%;border-radius:6px;margin-top:8px}table{width:100%;border-collapse:collapse}
td{padding:3px 0;border-top:1px solid var(--line);vertical-align:top}td.r{text-align:right;white-space:nowrap}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin:6px 0}
.bar i{display:block;height:100%;background:var(--ok)}
form.act.q button{padding:3px 8px;font-size:13px;background:var(--line);color:var(--ink)}
form.act{margin:6px 0}form.act button{font:inherit;padding:6px 12px;border:0;border-radius:6px;background:var(--ok);color:#fff;cursor:pointer}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _dur(s: float | None) -> str:
    if s is None:
        return "–"
    m = int(s // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def _img(path: str | None) -> str:
    if not path:
        return ""
    return f'<img src="{_e("/files/" + quote(path))}" alt="latest snapshot" loading="lazy">'


def _state_class(p: dict[str, Any]) -> str:
    if not p.get("connected"):
        return "bad"
    sd = p.get("last_shutdown") or {}
    if sd.get("expected"):
        return ""
    if p.get("klippy") not in ("ready", None) or sd:
        return "bad"
    return "ok" if p.get("state") in ("printing", "paused") else ""


def _bed_button(name: str, csrf: str, token: str | None) -> str:
    action = f"/status/bed/{quote(name)}" + (f"?token={quote(token)}" if token else "")
    return (
        f'<form class="act" method="post" action="{_e(action)}">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}"><button type="submit">Bed cleared</button></form>'
    )


def _queue_buttons(j: dict[str, Any], i: int, n: int, csrf: str) -> str:
    """The queue controls on one job: posted to `/queue` with the page's CSRF token; never a start."""
    jid = _e(j.get("id"))
    acts = []
    if i > 0:
        acts += [("top", "Top"), ("up", "↑")]
    if i < n - 1:
        acts.append(("down", "↓"))
    acts += [("offer", "Offer now"), ("skip", "Skip")]
    hidden = (
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="job_id" value="{jid}">'
    )
    moves = "".join(
        '<form class="act q" method="post" action="/queue" style="display:inline;margin:0">'
        f'{hidden}<input type="hidden" name="action" value="move">'
        f'<input type="hidden" name="to" value="{_e(t)}"><button>Move to {_e(t)}</button></form> '
        for t in j.get("move_to") or []
    )
    return (
        '<form class="act q" method="post" action="/queue" style="margin:4px 0 0">'
        + hidden
        + "".join(
            f'<button name="action" value="{a}">{_e(label)}</button> '
            for a, label in acts
        )
        + "</form>"
        + moves
    )


def render(
    data: dict[str, Any],
    now: datetime | None = None,
    csrf: str | None = None,
    token: str | None = None,
    message: str | None = None,
    error: str | None = None,
    inbox_count: int | None = None,
    operator: bool = False,
) -> str:
    """With `csrf`, an occupied bed on an idle printer gets the Bed cleared button. With `inbox_count` (a signed-in
    operator), the Inbox tab shows the count. With `operator` (signed in, not just the token), each queued job gets
    ↑ / ↓ / Top, Offer now and Skip."""
    now = now or datetime.now().astimezone()
    cards = []
    note = (f'<p class="ok">{_e(message)}</p>' if message else "") + (
        f'<p class="bad">{_e(error)}</p>' if error else ""
    )
    places = data.get("locations") or []
    if len(places) > 1:
        here = data.get("location")
        tq = f"&token={quote(token)}" if token else ""
        note = (
            '<nav class="tabs">'
            + f'<a href="/status{"?token=" + quote(token) if token else ""}"'
            + (' class="on"' if not here else "")
            + ">all places</a>"
            + "".join(
                f'<a href="/status?location={quote(pl)}{tq}"'
                + (' class="on"' if pl == here else "")
                + f">{_e(pl)}</a>"
                for pl in places
            )
            + "</nav>"
            + note
        )
    for name, p in sorted(data["printers"].items()):
        state = (
            (p.get("state") or p.get("klippy") or "unknown")
            if p.get("connected")
            else "offline"
        )
        rows = []
        if p.get("powered_off"):
            rows.append(
                '<p class="mute">Powered off (normal when idle). The next print powers it on.</p>'
            )
        elif p.get("activity"):
            rows.append(f"<p>{_e(p['activity'])}</p>")
        if p.get("last_shutdown"):
            sd = p["last_shutdown"]
            cls, label = (
                ("", "Klipper shut down with mains off")
                if sd.get("expected")
                else ("bad", "Klipper shut down")
            )
            rows.append(
                f'<p class="{cls}">{label}: {_e(str(sd["cause"]).replace("_", " "))} — {_e(sd["hint"])}</p>'
            )
        if p.get("plug_unreadable"):
            rows.append(
                '<p class="warn">Can\'t read its power plug: a print may not be able to power it on.</p>'
            )
        if p.get("down_since"):
            t = float(p["down_since"])
            rows.append(
                f'<p class="bad">Down for {_e(nudges.ago(time.time() - t))}, since '
                f"{_e(datetime.fromtimestamp(t).astimezone().strftime('%m/%d %H:%M'))}</p>"
            )
        if p.get("config_changed"):
            c = p["config_changed"]
            rows.append(
                f"<p>Klipper config changed {_e(nudges.ago(time.time() - float(c['at'])))} ago: "
                f"{_e(c['path'])} (+{int(c['plus'])} −{int(c['minus'])})</p>"
            )
        prog = p.get("progress_pct")
        if prog is not None:
            rows.append(
                f'<div class="bar"><i style="width:{max(0.0, min(100.0, float(prog))):.0f}%"></i></div>'
                f"<p>{float(prog):.0f}% · {_e(p.get('job') or '')} · finishes in {_dur(p.get('finishes_in_s'))}</p>"
            )
        bed = _e(p.get("bed") or "unknown")
        if (
            p.get("bed") == "occupied"
            and p.get("bed_since")
            and p.get("state") not in ("printing", "paused")
        ):
            bed += f" for {_e(nudges.ago(time.time() - float(p['bed_since'])))}"
            if p.get("queue_jobs"):
                bed += f" · <b>{len(p['queue_jobs'])} job(s) waiting</b>"
        rows.append(
            f'<p class="mute">Bed {bed} · {_e(p.get("material") or "no material set")}</p>'
        )
        why = phase.bed_note(p, p.get("bed"), p.get("waiting"))
        if csrf and why is None:
            rows.append(_bed_button(name, csrf, token))
        elif why:
            rows.append(f'<p class="mute">{_e(why)}</p>')
        queue = p.get("queue_jobs") or []
        if queue:
            rows.append(
                "<table>"
                + "".join(
                    f'<tr><td>{_e(j["name"])} <span class="mute">{_e(j.get("material"))}</span>'
                    + (' <span class="warn">blocked</span>' if j.get("blocked") else "")
                    + (
                        _queue_buttons(j, i, len(queue), csrf)
                        if operator and csrf
                        else ""
                    )
                    + f'</td><td class="r">{_dur(j.get("est_seconds"))}</td></tr>'
                    for i, j in enumerate(queue)
                )
                + "</table>"
            )
        else:
            rows.append('<p class="mute">Queue empty</p>')
        due = p.get("maintenance_due") or []
        if due:
            rows.append(f'<p class="warn">Maintenance due: {_e(", ".join(due))}</p>')
        rows.append(_img(p.get("snapshot")))
        cards.append(
            f'<section class="card"><h2>{_e(name)} <span class="{_state_class(p)}">{_e(state)}</span></h2>'
            + "".join(rows)
            + "</section>"
        )
    batches = [
        f"<p>{_e(b['name'])}: {_e(b['done'])} of {_e(b['total'])} done"
        + (
            f', <span class="bad">{_e(b["failed"])} failed</span>'
            if b.get("failed")
            else ""
        )
        + f' <span class="mute">· {_dur(b.get("remaining_s"))} to go</span></p>'
        for b in data.get("batches") or []
    ]
    if batches:
        cards.append(
            '<section class="card"><h2>Batches</h2>' + "".join(batches) + "</section>"
        )
    if planned := data.get("plan"):
        cards.append(
            '<section class="card"><h2>Plan</h2>'
            + "".join(
                f"<p><b>{_e(n)}</b></p>"
                + "".join(f'<p class="mute">{_e(line)}</p>' for line in lines)
                for n, lines in sorted(planned.items())
            )
            + "</section>"
        )
    if week := data.get("week"):
        line = (
            f"{_e(week['prints'])} print(s), {_e(week['failed'])} failed · {_e(week['hours'])} h · "
            f"{_e(week['grams'])} g"
            + (f" · {_e(week['kwh'])} kWh" if week.get("kwh") else "")
        )
        why = ", ".join(
            f"{r['reason'].replace('_', ' ')} ×{r['count']}"
            for r in week.get("reasons") or []
        )
        cards.append(
            '<section class="card"><h2>This week</h2>'
            f"<p>{line}</p>"
            + (f'<p class="mute">{_e(why)}</p>' if why else "")
            + "</section>"
        )
    upkeep = []
    for r in data.get("reorder") or []:
        upkeep.append(
            f'<p class="warn">{_e(r["material"])}: {_e(r["after_queue_g"])} g left after the queue</p>'
        )
    for d in data.get("drying") or []:
        upkeep.append(
            f'<p class="warn">Dry the {_e(d["material"])} on {_e(d["printer"])} ({_e(d["days_open"])} days open)</p>'
        )
    for f in data.get("forecast") or []:
        if f.get("days_left") is not None:
            upkeep.append(
                f'<p class="mute">{_e(f["material"])}: about {_e(round(f["days_left"]))} days left at recent use '
                f"({_e(f['per_day_g'])} g a day)</p>"
            )
    if upkeep:
        cards.append(
            '<section class="card"><h2>Filament</h2>' + "".join(upkeep) + "</section>"
        )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="30"><title>print-warden</title>'
        f"<style>{CSS}{nav.CSS}</style></head><body><main>"
        + nav.bar("status", token, inbox_count)
        + f'<h1>print-warden <span class="mute">{_e(data.get("version"))} · {now:%H:%M}</span>'
        + (' <span class="warn">· away</span>' if data.get("away") else "")
        + "</h1>"
        + note
        + f'<div class="grid">{"".join(cards)}</div></main></body></html>'
    )
