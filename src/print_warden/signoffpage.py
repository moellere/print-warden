"""`/signoff`: the live-validation sign-off from a browser, the same `validation.json` as `print-warden validate`.

One card per printer: the rows not yet settled (signed, n/a or tied to an issue), each with what it asks of the
operator, its last result and what can be done from here; then the settled rows, folded. A signed-in operator can
run a row's checks (first its setup, when it has one), sign a row judged by eye or one whose checks passed, mark a
row n/a with a reason, and stage a test cube with or without its Start offer. A run goes on in the warden while the
page refreshes, and its output shows at the top. Anyone with the token or the sign-in can read the page and download
the sign-off table; nothing on it starts a print (a Start offer still needs a tap).
"""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import quote

from . import nav, validate
from .status import CSS

PAGE_CSS = """
main>section.card{margin-bottom:12px}
.row{border-top:1px solid var(--line);padding:8px 0}
.row form,form.stage{display:flex;gap:4px;flex-wrap:wrap;align-items:center;margin:4px 8px 0 0}
.row input[type=text]{width:7em;padding:3px 6px}
.row input.why{width:14em}
.row button,form.stage button{padding:3px 8px;font-size:13px}
pre{white-space:pre-wrap;font-size:13px;background:var(--bg);padding:8px;border-radius:6px}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _hidden(csrf: str, **kw: Any) -> str:
    return f'<input type="hidden" name="csrf" value="{_e(csrf)}">' + "".join(
        f'<input type="hidden" name="{k}" value="{_e(v)}">' for k, v in kw.items()
    )


def _initials(by: str) -> str:
    return f'<input type="text" name="by" value="{_e(by)}" placeholder="initials" maxlength="8" required>'


def _open_row(
    n: int, printer: str, results: validate.Results, csrf: str | None, by: str
) -> str:
    row = validate.ROWS[n]
    e = results.get(n, printer)
    tags = [row.kind]
    if n in validate.CI_ROWS:
        tags.append("CI covers the warden's side")
    if row.every_printer:
        tags.append("one run covers every printer")
    last = validate.cell(e)
    out = (
        f'<div class="row"><b>{n}</b> {_e(validate.TITLES[n])} <span class="mute">[{_e("; ".join(tags))}]</span>'
        + (
            f' <span class="{"bad" if e and e["result"] == "fail" else "ok"}">{_e(last)}</span>'
            if last
            else ""
        )
    )
    if row.ask:
        out += f'<br><span class="mute">{_e(row.ask)}</span>'
    if csrf:
        if row.check:
            setup = (
                f'<label><input type="checkbox" name="setup" value="1"> first: {_e(row.setup_does)}</label>'
                if row.setup
                else ""
            )
            out += (
                '<form method="post" action="/signoff">'
                + _hidden(csrf, action="run", row=n, printer=printer)
                + setup
                + _initials(by)
                + "<button>Run the check</button></form>"
            )
        if not row.check or (e and e["result"] == "pass"):
            out += (
                '<form method="post" action="/signoff">'
                + _hidden(csrf, action="sign", row=n, printer=printer)
                + _initials(by)
                + "<button>Sign</button></form>"
            )
        out += (
            '<form method="post" action="/signoff">'
            + _hidden(csrf, action="na", row=n, printer=printer)
            + '<input type="text" class="why" name="why" placeholder="why it does not apply" required>'
            + "<button>n/a</button></form>"
        )
    return out + "</div>"


def _printer(printer: str, results: validate.Results, csrf: str | None, by: str) -> str:
    open_rows = [
        n for n in validate.TITLES if not validate._settled(results, n, printer)
    ]
    done = [n for n in validate.TITLES if n not in open_rows]
    head = (
        f'<h2>{_e(printer)} <span class="{"warn" if open_rows else "ok"}">'
        + (f"{len(open_rows)} row(s) left" if open_rows else "every row settled")
        + "</span></h2>"
    )
    stage = (
        '<form class="stage" method="post" action="/signoff">'
        + _hidden(csrf, action="stage", printer=printer)
        + "<button>Stage a test cube</button>"
        + '<label><input type="checkbox" name="offer" value="1"> and send its Start offer</label></form>'
        if csrf
        else ""
    )
    rows = "".join(_open_row(n, printer, results, csrf, by) for n in open_rows)
    settled = (
        f"<details><summary>{len(done)} settled</summary><table>"
        + "".join(
            f'<tr><td>{n}</td><td>{_e(validate.TITLES[n])}</td><td class="r">'
            f"{_e(validate.cell(results.get(n, printer)))}</td></tr>"
            for n in done
        )
        + "</table></details>"
        if done
        else ""
    )
    return f'<section class="card">{head}{stage}{rows}{settled}</section>'


def _run(run: dict[str, Any] | None) -> str:
    if not run:
        return ""
    state = (
        "running"
        if not run.get("done")
        else ("passed" if run.get("rc") == 0 else "did not pass")
    )
    cls = "" if not run.get("done") else ("ok" if run.get("rc") == 0 else "bad")
    return (
        f'<section class="card"><h2>{_e(run["what"])} <span class="{cls}">{state}</span></h2>'
        f"<pre>{_e(chr(10).join(run.get('lines') or []))}</pre></section>"
    )


def render(
    printers: list[str],
    results: validate.Results,
    run: dict[str, Any] | None = None,
    csrf: str | None = None,
    token: str | None = None,
    inbox_count: int | None = None,
    message: str | None = None,
    error: str | None = None,
) -> str:
    """`csrf` only for a signed-in operator: without it the page only reads."""
    by = str(results.data.get("last_by") or "")
    report = "/signoff/report" + (f"?token={quote(token)}" if token else "")
    refresh = (
        '<meta http-equiv="refresh" content="5">' if run and not run.get("done") else ""
    )
    notes = (f'<p class="ok">{_e(message)}</p>' if message else "") + (
        f'<p class="bad">{_e(error)}</p>' if error else ""
    )
    who = (
        ""
        if csrf
        else '<p class="mute">Sign in as the operator to run, sign or mark rows from here.</p>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{refresh}<title>Sign-off · print-warden</title>"
        f"<style>{CSS}{nav.CSS}{PAGE_CSS}</style></head><body><main>"
        + nav.bar("signoff", token, inbox_count)
        + f'<h1>Sign-off <span class="mute"><a href="{_e(report)}">sign-off table</a></span></h1>'
        + who
        + notes
        + _run(run)
        + "".join(_printer(p, results, csrf, by) for p in printers)
        + "</main></body></html>"
    )


def report(printers: list[str], results: validate.Results, table: str) -> str:
    """The rows left per printer and `table` (`validate.report`), as Markdown."""
    left = []
    for p in printers:
        open_rows = [n for n in validate.TITLES if not validate._settled(results, n, p)]
        left.append(
            f"- {p}: "
            + (
                ", ".join(f"{n} ({validate.TITLES[n]})" for n in open_rows)
                if open_rows
                else "every row settled"
            )
        )
    return "# Live validation sign-off\n\n" + "\n".join(left) + "\n\n" + table + "\n"
