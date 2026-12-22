"""Klipper config history: every version of each printer's `*.cfg` files, kept by the warden.

A capture lists Moonraker's `config` root, downloads each tracked file whose modified time moved, and stores its
text when the content changed (or marks it gone when it left the listing). The first capture of a printer is its
baseline; later ones report what changed. Read-only on the printer: only `/server/files` GETs.

Tracked: `*.cfg` anywhere under the config root, except Klipper's SAVE_CONFIG backups (`printer-YYYYMMDD_HHMMSS.cfg`)
and hidden paths, and except a printer's `config_ignore` globs (Klipper's `saved_variables.cfg` by default, which
macros rewrite during prints). Versions recorded before a file was ignored stay, readable by path. `moonraker.conf` and other non-`.cfg` files are left alone."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import moonraker

KEEP = 50
"""Versions kept per file; older ones are pruned."""
MAX_BYTES = 512 * 1024
"""A file larger than this is skipped (no Klipper config is)."""
DIFF_MAX_LINES = 400

_BACKUP = re.compile(r"-\d{8}_\d{6}\.cfg$")


def ignored(path: str, ignore: tuple[str, ...]) -> bool:
    """Whether a glob in `ignore` matches the path or its file name."""
    name = path.rsplit("/", 1)[-1]
    return any(
        fnmatch.fnmatchcase(path, g) or fnmatch.fnmatchcase(name, g) for g in ignore
    )


def tracked(path: str) -> bool:
    return (
        path.endswith(".cfg")
        and not _BACKUP.search(path)
        and not any(part.startswith(".") for part in path.split("/"))
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def counts(old: str | None, new: str | None) -> tuple[int, int]:
    """Lines added and removed going from `old` to `new`."""
    plus = minus = 0
    for line in difflib.unified_diff(
        (old or "").splitlines(), (new or "").splitlines(), lineterm="", n=0
    ):
        if line.startswith("+") and not line.startswith("+++"):
            plus += 1
        elif line.startswith("-") and not line.startswith("---"):
            minus += 1
    return plus, minus


def diff(
    old: str | None, new: str | None, path: str, a: str = "before", b: str = "after"
) -> str:
    lines = list(
        difflib.unified_diff(
            (old or "").splitlines(),
            (new or "").splitlines(),
            f"{a}/{path}",
            f"{b}/{path}",
            lineterm="",
        )
    )
    if len(lines) > DIFF_MAX_LINES:
        lines = lines[:DIFF_MAX_LINES] + [f"… {len(lines) - DIFF_MAX_LINES} more lines"]
    return "\n".join(lines)


def summary(changes: list[dict[str, Any]]) -> str:
    """`printer.cfg (+3 −1), macros.cfg (new)` for an event message."""
    parts = []
    for c in changes:
        if c["change"] == "added":
            parts.append(f"{c['path']} (new)")
        elif c["change"] == "removed":
            parts.append(f"{c['path']} (removed)")
        else:
            parts.append(f"{c['path']} (+{c['plus']} −{c['minus']})")
    return ", ".join(parts)


class ConfigStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "create table if not exists versions (id integer primary key, printer text, path text, ts real,"
            " modified real, sha text, content text, gone integer default 0)"
        )
        self._db.execute(
            "create index if not exists versions_pp on versions (printer, path, id)"
        )
        self._db.commit()

    def latest(self, printer: str) -> dict[str, dict[str, Any]]:
        """Each file's newest version (gone ones included), by path."""
        rows = self._db.execute(
            "select v.id, v.path, v.ts, v.modified, v.sha, v.gone from versions v join"
            " (select path, max(id) m from versions where printer=? group by path) l"
            " on v.id = l.m",
            (printer,),
        )
        return {
            p: {
                "id": i,
                "path": p,
                "ts": ts,
                "modified": mod,
                "sha": sha,
                "gone": bool(g),
            }
            for i, p, ts, mod, sha, g in rows
        }

    def content(self, version_id: int) -> str | None:
        row = self._db.execute(
            "select content from versions where id=?", (version_id,)
        ).fetchone()
        return row[0] if row else None

    def previous(
        self, printer: str, path: str, version_id: int
    ) -> dict[str, Any] | None:
        row = self._db.execute(
            "select id, content from versions where printer=? and path=? and id<? order by id desc limit 1",
            (printer, path, version_id),
        ).fetchone()
        return {"id": row[0], "content": row[1]} if row else None

    def get(self, printer: str, version_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "select id, path, ts, content, gone from versions where printer=? and id=?",
            (printer, version_id),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "path": row[1],
            "ts": row[2],
            "content": row[3],
            "gone": bool(row[4]),
        }

    def add(
        self,
        printer: str,
        path: str,
        ts: float,
        modified: float | None,
        content: str | None,
    ) -> int:
        cur = self._db.execute(
            "insert into versions (printer, path, ts, modified, sha, content, gone) values (?,?,?,?,?,?,?)",
            (
                printer,
                path,
                ts,
                modified,
                _sha(content) if content is not None else None,
                content,
                int(content is None),
            ),
        )
        self._db.execute(
            "delete from versions where printer=? and path=? and id not in"
            " (select id from versions where printer=? and path=? order by id desc limit ?)",
            (printer, path, printer, path, KEEP),
        )
        self._db.commit()
        return int(cur.lastrowid or 0)

    def touch(self, version_id: int, modified: float) -> None:
        """A file saved without a change: remember its new modified time so it is not downloaded again."""
        self._db.execute(
            "update versions set modified=? where id=?", (modified, version_id)
        )
        self._db.commit()

    def history(
        self,
        printer: str,
        path: str | None = None,
        limit: int = 20,
        ignore: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """Versions newest first, each with what it changed from the one before. `ignore` leaves out files, unless
        `path` asks for one."""
        q = "select id, path, ts, content, gone from versions where printer=?"
        args: list[Any] = [printer]
        if path:
            q += " and path=?"
            args.append(path)
        elif skip := [p for p in self.latest(printer) if ignored(p, ignore)]:
            q += f" and path not in ({','.join('?' * len(skip))})"
            args += skip
        q += " order by id desc limit ?"
        args.append(limit)
        first = self._db.execute(
            "select min(ts) from versions where printer=?", (printer,)
        ).fetchone()[0]
        out = []
        for i, p, ts, content, gone in self._db.execute(q, args).fetchall():
            prev = self.previous(printer, p, i)
            if gone:
                change = "removed"
            elif prev is None:
                # in the baseline, or a file that appeared later
                change = "first seen" if ts == first else "added"
            elif prev["content"] is None:
                change = "added"
            else:
                change = "changed"
            plus, minus = counts(prev["content"] if prev else None, content)
            out.append(
                {
                    "version": i,
                    "path": p,
                    "at": ts,
                    "change": change,
                    "plus": plus if change != "first seen" else 0,
                    "minus": minus,
                }
            )
        return out

    def last_change(
        self, printer: str, ignore: tuple[str, ...] = ()
    ) -> dict[str, Any] | None:
        """The newest version that changed something (not a file's first sighting)."""
        for v in self.history(printer, limit=200, ignore=ignore):
            if v["change"] != "first seen":
                return v
        return None

    def changes_since(
        self, printer: str, since: float, ignore: tuple[str, ...] = ()
    ) -> list[str]:
        """Paths changed after `since` (first sightings aside)."""
        paths: list[str] = []
        for v in self.history(printer, limit=200, ignore=ignore):
            if v["at"] <= since:
                break
            if v["change"] != "first seen" and v["path"] not in paths:
                paths.append(v["path"])
        return paths


async def capture(
    store: ConfigStore,
    printer: str,
    base_url: str,
    now: float | None = None,
    ignore: tuple[str, ...] = (),
) -> tuple[bool, list[dict[str, Any]]]:
    """Record what changed on `printer`. Returns (baseline, changes): baseline is True on the first capture, when
    every file is a first sighting rather than a change."""
    now = time.time() if now is None else now
    known = store.latest(printer)
    baseline = not known
    listed = {
        f["path"]: f
        for f in await moonraker.config_files(base_url)
        if tracked(str(f.get("path") or ""))
        and not ignored(str(f["path"]), ignore)
        and int(f.get("size") or 0) <= MAX_BYTES
    }
    changes: list[dict[str, Any]] = []
    for path, f in sorted(listed.items()):
        last = known.get(path)
        modified = float(f.get("modified") or 0)
        if last and not last["gone"] and last["modified"] == modified:
            continue
        text = await moonraker.config_file(base_url, path)
        if last and not last["gone"] and last["sha"] == _sha(text):
            store.touch(last["id"], modified)
            continue
        old = store.content(last["id"]) if last else None
        store.add(printer, path, now, modified, text)
        if baseline:
            continue
        plus, minus = counts(old, text)
        changes.append(
            {
                "path": path,
                "change": "changed" if last and not last["gone"] else "added",
                "plus": plus,
                "minus": minus,
            }
        )
    for path, last in sorted(known.items()):
        if path not in listed and not last["gone"] and not ignored(path, ignore):
            store.add(printer, path, now, None, None)
            changes.append({"path": path, "change": "removed", "plus": 0, "minus": 0})
    return baseline, changes
