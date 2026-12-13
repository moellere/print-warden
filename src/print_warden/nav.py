"""The tab bar every page a person uses carries: Status, History, Inbox, Add a print, Spools, Health, Sign-off, and
Spoolman's own UI.
Health is `/health`, the readable page; it links the raw `/healthz` JSON.

The current page is marked. A page opened with `?token=` keeps it on the tabs that take the token (Status, History,
Add a print, Spools, Health, Sign-off); the Inbox takes only the operator's sign-in. The Inbox tab appears only when
sign-in is on, with the count of waiting prompts when the reader is signed in. `configure` is called once by the
server with what it knows from the config, so the page renderers stay pure.
"""

from __future__ import annotations

import html
from urllib.parse import quote

CSS = """
nav.tabs{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 14px}
nav.tabs a{padding:6px 12px;border:1px solid var(--line);border-radius:999px;color:var(--ink);text-decoration:none;
background:var(--card);font-size:14px}
nav.tabs a.on{background:var(--ink);color:var(--bg);border-color:var(--ink)}
nav.tabs a.warn{border-color:var(--warn);color:var(--warn)}
"""

_TOKEN_PAGES = ("status", "history", "stage", "spools", "health", "signoff")
_SETTINGS: dict[str, object] = {"inbox": False, "spoolman": None}


def configure(inbox: bool, spoolman_url: str | None) -> None:
    _SETTINGS["inbox"] = inbox
    _SETTINGS["spoolman"] = spoolman_url


def bar(current: str, token: str | None = None, inbox_count: int | None = None) -> str:
    """The tabs, `current` (status, inbox, stage, spools) marked."""
    e = html.escape
    tabs: list[tuple[str, str, str]] = [("status", "/status", "Status")]
    tabs.append(("history", "/history", "History"))
    if _SETTINGS["inbox"]:
        label = "Inbox" + (f" ({inbox_count})" if inbox_count is not None else "")
        tabs.append(("inbox", "/inbox", label))
    tabs += [
        ("stage", "/stage", "Add a print"),
        ("spools", "/spools", "Spools"),
        ("health", "/health", "Health"),
        ("signoff", "/signoff", "Sign-off"),
    ]
    out = []
    for key, path, label in tabs:
        href = path + (
            f"?token={quote(token)}" if token and key in _TOKEN_PAGES else ""
        )
        cls = (
            "on"
            if key == current
            else ("warn" if key == "inbox" and inbox_count else "")
        )
        out.append(
            f'<a href="{e(href)}"'
            + (f' class="{cls}"' if cls else "")
            + f">{e(label)}</a>"
        )
    if _SETTINGS["spoolman"]:
        out.append(
            f'<a href="{e(str(_SETTINGS["spoolman"]))}" target="_blank" rel="noopener">Spoolman ↗</a>'
        )
    return '<nav class="tabs">' + "".join(out) + "</nav>"
