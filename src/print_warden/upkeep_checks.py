"""The warden's own upkeep on the Health page: printer host clocks, and whether a newer release is out.

`clock_skew` reads the HTTP `Date` header Moonraker sends and compares it with this host's clock at the middle of the
request: Moonraker's history (and so how a print restarted mid-way is settled) is stamped with the printer host's
clock, so a skew past `SKEW_WARN_S` is worth fixing with NTP. `latest_release` asks GitHub's public tags API for the
newest `vX.Y.Z` tag (releases are tags; the repository publishes no GitHub Release objects), once a day at most, and
sends nothing but that request; `server.update_check: false` turns it off. `minors_behind` says how far back the
running version is, for the weekly reminder. `upgrade_notes` reads CHANGELOG.md at the newest tag (one request per
tag) and `notes_between` keeps each release's upgrade notes newer than the running version, so a warden several
releases behind says what changes before it is updated.
`update_command` is how to update, by how the warden was deployed (`PRINT_WARDEN_BUILD`, set by the Dockerfile).
"""

from __future__ import annotations

import os
import time
from email.utils import parsedate_to_datetime

import httpx

SKEW_WARN_S = 30.0
TAGS_URL = "https://api.github.com/repos/moellere/print-warden/tags?per_page=50"
RELEASE_CACHE_S = 86400
_RELEASE: dict[str, object] = {"at": 0.0, "tag": None}
CHANGELOG_URL = (
    "https://raw.githubusercontent.com/moellere/print-warden/{tag}/CHANGELOG.md"
)
_NOTES: dict[str, list[dict[str, str]]] = {}
NOTES_MAX = 600


async def clock_skew(moonraker: str, client: httpx.AsyncClient) -> float | None:
    """The printer host's clock minus this host's, in seconds (positive: the printer is ahead); None if unknown."""
    t0 = time.time()
    try:
        r = await client.get(f"{moonraker.rstrip('/')}/server/info", timeout=5)
    except httpx.HTTPError:
        return None
    t1 = time.time()
    date = r.headers.get("date")
    if not date:
        return None
    try:
        theirs = parsedate_to_datetime(date).timestamp()
    except (TypeError, ValueError):
        return None
    return round(theirs - (t0 + t1) / 2, 1)


def _version(tag: str) -> tuple[int, ...]:
    out = []
    for part in tag.lstrip("v").split("."):
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits or 0))
    return tuple(out)


def newer(latest: str | None, running: str) -> bool:
    return bool(latest) and _version(str(latest)) > _version(running)


def minors_behind(latest: str | None, running: str) -> int:
    """Minor releases between the running version and the latest (a newer major counts as many)."""
    if not newer(latest, running):
        return 0
    lt, rn = (_version(str(latest)) + (0, 0))[:2], (_version(running) + (0, 0))[:2]
    return 100 if lt[0] > rn[0] else lt[1] - rn[1]


def newest_tag(tags: list[str]) -> str | None:
    """The highest `vX.Y.Z` among the tag names; anything else (`v1.0.0rc1`-style or unrelated tags) is skipped."""
    ok = [
        t
        for t in tags
        if t.startswith("v") and all(p.isdigit() for p in t[1:].split("."))
    ]
    return max(ok, key=_version) if ok else None


async def latest_release(
    client: httpx.AsyncClient, now: float | None = None
) -> str | None:
    t = time.time() if now is None else now
    if _RELEASE["tag"] and t - float(_RELEASE["at"]) < RELEASE_CACHE_S:  # type: ignore[arg-type]
        return str(_RELEASE["tag"])
    try:
        r = await client.get(
            TAGS_URL, timeout=5, headers={"Accept": "application/vnd.github+json"}
        )
        tag = (
            newest_tag([str(t.get("name") or "") for t in r.json()])
            if r.status_code == 200
            else None
        )
    except (httpx.HTTPError, ValueError):
        tag = None
    if tag:
        _RELEASE.update(at=t, tag=tag)
    return str(tag) if tag else None


def update_command(tag: str) -> str:
    """How to update, by how the warden was deployed. A source build may sit in a git clone or in a copy of the
    release files (`update.sh`), which the container cannot tell apart, so both ways are named."""
    if os.environ.get("PRINT_WARDEN_BUILD") == "image":
        return "docker compose pull && docker compose up -d"
    return (
        f"./update.sh {tag} in the deploy folder (in a git clone: git fetch --tags && git checkout {tag}, "
        "then docker compose up -d --build)"
    )


def notes_between(changelog: str, running: str, latest: str) -> list[dict[str, str]]:
    """Each `## X.Y.Z` section newer than `running` and not newer than `latest`, newest first, as {version, notes}:
    the text after **Upgrade notes:** in its opening paragraph (the whole paragraph when it has none)."""
    out = []
    for block in changelog.split("\n## ")[1:]:
        head, _, body = block.partition("\n")
        version = head.strip()
        if not version[:1].isdigit():
            continue
        if not (newer(version, running) and not newer(version, latest)):
            continue
        para = " ".join(body.strip().split("\n\n")[0].split())
        _, marker, after = para.partition("**Upgrade notes:**")
        text = (after if marker else para).strip()
        if len(text) > NOTES_MAX:
            text = text[: NOTES_MAX - 1].rstrip() + "…"
        out.append({"version": version, "notes": text})
    return sorted(out, key=lambda n: _version(n["version"]), reverse=True)


async def upgrade_notes(
    client: httpx.AsyncClient, tag: str, running: str
) -> list[dict[str, str]]:
    """`notes_between` from CHANGELOG.md at `tag`; empty when it cannot be read. Fetched once per tag."""
    if tag not in _NOTES:
        try:
            r = await client.get(CHANGELOG_URL.format(tag=tag), timeout=5)
        except httpx.HTTPError:
            return []
        if r.status_code != 200:
            return []
        _NOTES[tag] = notes_between(r.text, "0", tag)
    return [n for n in _NOTES[tag] if newer(n["version"], running)]
