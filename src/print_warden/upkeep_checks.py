"""The warden's own upkeep on the Health page: printer host clocks, and whether a newer release is out.

`clock_skew` reads the HTTP `Date` header Moonraker sends and compares it with this host's clock at the middle of the
request: Moonraker's history (and so how a print restarted mid-way is settled) is stamped with the printer host's
clock, so a skew past `SKEW_WARN_S` is worth fixing with NTP. `latest_release` asks GitHub's public releases API for
the newest tag, once a day at most, and sends nothing but that request; `server.update_check: false` turns it off.
`update_command` is how to update, by how the warden was deployed (`PRINT_WARDEN_BUILD`, set by the Dockerfile).
"""

from __future__ import annotations

import os
import time
from email.utils import parsedate_to_datetime

import httpx

SKEW_WARN_S = 30.0
RELEASES_URL = "https://api.github.com/repos/moellere/print-warden/releases/latest"
RELEASE_CACHE_S = 86400
_RELEASE: dict[str, object] = {"at": 0.0, "tag": None}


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


async def latest_release(
    client: httpx.AsyncClient, now: float | None = None
) -> str | None:
    t = time.time() if now is None else now
    if _RELEASE["tag"] and t - float(_RELEASE["at"]) < RELEASE_CACHE_S:  # type: ignore[arg-type]
        return str(_RELEASE["tag"])
    try:
        r = await client.get(
            RELEASES_URL, timeout=5, headers={"Accept": "application/vnd.github+json"}
        )
        tag = r.json().get("tag_name") if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        tag = None
    if tag:
        _RELEASE.update(at=t, tag=tag)
    return str(tag) if tag else None


def update_command(tag: str) -> str:
    """How to update, by how the warden was deployed. A source build may sit in a git clone or in a copy of the
    release files, which the container cannot tell apart, so both ways are named."""
    if os.environ.get("PRINT_WARDEN_BUILD") == "image":
        return "docker compose pull && docker compose up -d"
    return (
        f"bring the deploy folder to {tag} (in a git clone: git fetch --tags && git checkout {tag}; "
        f"otherwise copy in the {tag} release files), then docker compose up -d --build"
    )
