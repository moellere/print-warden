"""ASGI app: MCP (Streamable HTTP at /mcp), Obico webhook receiver, snapshot files, health.
With PRINT_WARDEN_TOKEN set, every route except /healthz, /files, one-time upload links and the two secret-checked webhooks needs it."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import secrets
import shlex
import shutil
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from . import (
    __version__,
    calibration,
    cameras,
    checks,
    config,
    digest,
    energy,
    failures,
    footprint,
    ha_entities,
    healthpage,
    historypage,
    inbox,
    inline_model,
    intake,
    moonraker,
    mqtt_entities,
    nav,
    ntfy,
    nudges,
    outcome,
    park,
    plan,
    policy,
    presence,
    retention,
    rules,
    schedule,
    setup_gaps,
    signin,
    signoffpage,
    slicer,
    spoolpage,
    spools,
    stage,
    stats,
    status,
    threemf,
    upkeep,
    upkeep_checks,
    validate,
)
from . import config_history as confhist
from . import health as phealth
from .bedcheck import BedStore
from .events import Event, EventStore
from .ha import HAClient, obico_event_to_alert
from .ha_events import watch_notification_actions
from .jobs import JobStore
from .remote import BrowserLogin, RemoteGate, TokenChecker, install_tool_gate
from .spoolman import Spoolman
from .watcher import PrinterWatcher, restart_tag

log = logging.getLogger("print_warden")
CFG = config.load(os.environ.get("PRINT_WARDEN_CONFIG", "printers.yaml"))
STORE = EventStore(CFG.storage_dir / "events.db")
HA = HAClient(CFG.ha) if CFG.ha else None
JOBS = JobStore(CFG.storage_dir / "jobs.db")
nav.configure(bool(CFG.operator_password), CFG.spoolman_url)
if HA:
    HA.on_prompt = lambda tag, title, message, actions, image: inbox.record(
        JOBS, tag, title, message, actions, image
    )
    HA.on_clear = lambda tag: inbox.clear(JOBS, tag)
    if CFG.operator_password:
        HA.inbox_url = f"{CFG.public_url}/inbox"
    if CFG.ntfy:
        NTFY = ntfy.Ntfy(
            CFG.ntfy,
            ntfy.secret(JOBS),
            CFG.public_url,
            click=HA.inbox_url,
        )
        HA.push = NTFY.send
        HA.push_only = CFG.ntfy.only
SPOOLMAN = Spoolman(CFG.spoolman_url) if CFG.spoolman_url else None
BED = BedStore(CFG.storage_dir / "bed.db")
CONFIGS = confhist.ConfigStore(CFG.storage_dir / "config.db")
WATCHERS: dict[str, PrinterWatcher] = {
    n: PrinterWatcher(CFG, p, STORE, HA, JOBS, SPOOLMAN, BED, CONFIGS)
    for n, p in CFG.printers.items()
}
UPLOADS = CFG.storage_dir / "models"
JOBDIR = CFG.storage_dir / "jobs"
PUBLIC_DIRS = ("snapshots", "timelapse", "jobs")
MODEL_SUFFIXES = (".stl", ".scad", ".3mf")
MAX_MODEL_BYTES = 100 * 1024 * 1024

mcp = FastMCP(
    "print-warden",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    instructions="Print manager for the 3D printers: slice and stage jobs, start them only with the operator's "
    "permission (phone tap or quoted chat consent), and monitor via Moonraker rules, Obico verdicts and cameras. "
    "After a print the bed is occupied until the operator clears it; only the operator can say it is clear. "
    "Cancelling or resuming a running print and powering off are human actions (a tap on a warden notification counts; "
    "no tool here does them).",
)


def _w(printer: str) -> PrinterWatcher:
    if printer not in WATCHERS:
        raise ValueError(f"unknown printer {printer!r}; known: {sorted(WATCHERS)}")
    return WATCHERS[printer]


def _eta_free_s(name: str) -> float | None:
    """Seconds until the printer could take a new job: what is left of the current print plus its queue.
    None when it cannot print at all (Moonraker down, or Klipper down without a power device to bring it up)."""
    w = WATCHERS[name]
    st = w.status()
    klippy_ok = st.get("klippy") == "ready" or bool(w.p.power_device)
    if not st.get("moonraker_connected") or not klippy_ok:
        return None
    left = 0.0
    if st.get("state") in ("printing", "paused"):
        rest = _print_left_s(name)
        left = 3600.0 if rest is None else rest
    return left + sum(_total_est(j) for j in JOBS.queue(name))


async def _resolve_printer(
    printer_or_location: str, material: str | None = None
) -> tuple[str, str]:
    """Accept a printer name or a location (e.g. 'wyola'). A location picks, among printers there that can print,
    the one with the right material loaded that frees up soonest. Returns (printer, why)."""
    key = printer_or_location.lower()
    if key in WATCHERS:
        return key, "named"
    cands = [n for n, w in WATCHERS.items() if (w.p.location or "").lower() == key]
    if not cands:
        raise ValueError(
            f"{printer_or_location!r} is neither a printer nor a location; printers: "
            f"{ {n: w.p.location for n, w in WATCHERS.items()} }"
        )
    ranked = []
    for n in cands:
        loaded = await _loaded(n)
        ok_mat = material is None or (loaded or "").upper() == material.upper()
        eta = _eta_free_s(n)
        ranked.append((not ok_mat, eta is None, eta or 0.0, n, loaded))
    ranked.sort()
    bad_mat, unavailable, eta, best, _ = ranked[0]
    if material is not None and bad_mat:
        raise ValueError(
            f"no printer at {key} has {material.upper()} loaded: "
            + "; ".join(f"{r[3]} has {r[4]}" for r in ranked)
        )
    if unavailable:
        raise ValueError(
            f"no printer at {key} can print right now: {[r[3] for r in ranked]}"
        )
    others = ", ".join(
        f"{r[3]} {r[2] / 60:.0f} min" for r in ranked[1:] if not r[0] and not r[1]
    )
    return best, f"free in {eta / 60:.0f} min" + (f" (vs {others})" if others else "")


@mcp.tool()
async def list_printers() -> list[dict[str, Any]]:
    """Printers under watch: location, live state, loaded material, cameras, slicer qualities. Pass a location
    (e.g. "wyola") instead of a printer name to submit_job and the warden routes by where the print is needed."""
    out = []
    for n, p in CFG.printers.items():
        st = WATCHERS[n].status()
        out.append(
            {
                "name": n,
                "location": p.location,
                "state": st.get("state"),
                "klippy": st.get("klippy"),
                "moonraker_connected": st.get("moonraker_connected"),
                "loaded_material": await _loaded(n),
                "active_spool": JOBS.kv_get(f"active_spool:{n}"),
                "cameras": sorted(p.cameras),
                "qualities": sorted(p.processes),
                "materials": sorted(p.filaments),
                "light": p.light,
                "bed": BED.state(n)["state"],
                "auto_start": p.auto_start,
            }
        )
    return out


async def _latest() -> str | None:
    if not CFG.update_check:
        return None
    async with httpx.AsyncClient(timeout=5) as c:
        return await upkeep_checks.latest_release(c)


@mcp.tool()
async def warden_version() -> dict[str, Any]:
    """The warden's running version, the newest release (checked at most daily; none with `server.update_check: false`)
    and, when that is newer, how to update and `upgrade_notes`: each release in between with what it asks of the
    operator (config keys, steps), from the CHANGELOG at the newest tag. Read-only."""
    latest = await _latest()
    newer = upkeep_checks.newer(latest, __version__)
    notes: list[dict[str, str]] = []
    if newer and latest:
        async with httpx.AsyncClient(timeout=5) as c:
            notes = await upkeep_checks.upgrade_notes(c, latest, __version__)
    return {
        "version": __version__,
        "latest": latest,
        "update_available": newer,
        "update": upkeep_checks.update_command(latest) if newer and latest else None,
        "upgrade_notes": notes,
    }


VERSION_NAG_S = 7 * 86400


async def version_tick(now: float | None = None) -> bool:
    """Once a week, an info alert while the warden runs more than one minor release behind. Returns whether it sent."""
    now = time.time() if now is None else now
    if not HA:
        return False
    last = JOBS.kv_get("version_nag")
    if last and now - float(last) < VERSION_NAG_S:
        return False
    latest = await _latest()
    if upkeep_checks.minors_behind(latest, __version__) <= 1 or not latest:
        return False
    await HA.alert(
        "warden",
        "info",
        f"print-warden {latest} is out",
        f"This warden runs {__version__}. Update: {upkeep_checks.update_command(latest)}",
    )
    JOBS.kv_set("version_nag", str(now))
    return True


@mcp.tool()
async def print_status(printer: str = "garagex4") -> dict[str, Any]:
    """Live state of one printer: job, progress, layer, temperatures, Klipper state, connection health, mains power."""
    w = _w(printer)
    st = w.status()
    if w.p.power_device:
        try:
            st["power"] = await moonraker.power(w.p.moonraker, w.p.power_device)
        except httpx.HTTPError as e:
            st["power"] = f"unknown ({e})"
    return st


@mcp.tool()
def get_events(
    printer: str | None = None,
    since_minutes: int = 240,
    limit: int = 40,
    min_severity: str = "info",
) -> list[dict[str, Any]]:
    """Recent warden events (rule hits, Obico verdicts, state changes), newest first."""
    return STORE.query(printer, time.time() - since_minutes * 60, limit, min_severity)


@mcp.tool()
async def get_snapshot(printer: str = "garagex4", camera: str = "bed") -> Image:
    """Fresh JPEG from one of the printer's cameras ('bed' = fixed whole-bed view, 'nozzle' = C920 on the X beam)."""
    p = _w(printer).p
    if camera not in p.cameras:
        raise ValueError(f"camera must be one of {sorted(p.cameras)}")
    data = await cameras.fetch(
        p.cameras[camera], p.rotate.get(camera, 0), flip_v=p.flip_v.get(camera, False)
    )
    cameras.save(CFG.storage_dir, p.name, camera, data)
    return Image(data=data, format="jpeg")


@mcp.tool()
async def send_alert(printer: str, message: str, severity: str = "info") -> bool:
    """Push a message through the Home Assistant alert fan-out (notification, phone, Echo Pyramid for warning+)."""
    _w(printer)
    ev = Event(printer, "manual", severity, message, alert=True)
    STORE.add(ev)
    return bool(HA and await HA.alert(printer, severity, "message", message))


def _job_public(job: dict[str, Any]) -> dict[str, Any]:
    j = dict(job)
    for k in ("preview", "gcode", "stl", "timelapse"):
        if j.get(k):
            j[k + "_url"] = (
                f"{CFG.public_url}/files/{Path(j[k]).relative_to(CFG.storage_dir)}"
            )
    j.pop("log", None)
    if j.get("est_seconds"):
        corrected = _corrected_est(j)
        j["est_corrected_seconds"] = corrected
        prep = _prep_s(j["printer"])
        j["est_prep_seconds"] = prep
        j["est_human"] = _hm(corrected) + (f" + {_hm(prep)} prep" if prep else "")
        j["est_human"] += (
            f" (Orca {_hm(j['est_seconds'])})" if corrected != j["est_seconds"] else ""
        )
    return j


def _hm(seconds: float) -> str:
    m = round(seconds / 60)
    return f"{m // 60}h {m % 60}m"


_CORRECTIONS: dict[str, tuple[float, float]] = {}


def _correction(printer: str) -> float:
    """This printer's estimate correction from its last 90 days of completed prints (cached for a minute)."""
    hit = _CORRECTIONS.get(printer)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    factor = stats.correction(JOBS.since(time.time() - 90 * 86400, printer), printer)
    _CORRECTIONS[printer] = (factor, time.time())
    return factor


def _corrected_est(job: dict[str, Any]) -> float:
    return round((job.get("est_seconds") or 0) * _correction(job["printer"]))


_PREPS: dict[str, tuple[float, float]] = {}


def _prep_s(printer: str) -> float:
    """This printer's usual time per print besides printing, from its last 90 days (cached for a minute)."""
    hit = _PREPS.get(printer)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    prep = stats.prep_s(JOBS.since(time.time() - 90 * 86400, printer), printer)
    _PREPS[printer] = (prep, time.time())
    return prep


def _total_est(job: dict[str, Any]) -> float:
    """Start to finish: the corrected print time plus the printer's prep. 0 when the job has no estimate."""
    est = _corrected_est(job)
    return est + _prep_s(job["printer"]) if est else 0


async def _spool_facts(printer: str) -> tuple[str | None, float | None]:
    """Material on the printer right now and grams left: the active spool from Spoolman, else the manual record
    (remaining weight unknown)."""
    sid = JOBS.kv_get(f"active_spool:{printer}")
    if sid and SPOOLMAN:
        try:
            spool = await SPOOLMAN.spool(int(sid))
            return spool["material"], spool.get("remaining_g")
        except (httpx.HTTPError, KeyError, ValueError) as e:
            log.warning("spoolman lookup failed: %s", e)
    return JOBS.kv_get(f"loaded_material:{printer}"), None


async def _loaded(printer: str) -> str | None:
    return (await _spool_facts(printer))[0]


async def _policy(job: dict[str, Any]) -> tuple[bool, list[str]]:
    w = _w(job["printer"])
    material, remaining = await _spool_facts(job["printer"])
    return policy.can_start(
        job,
        w.status(),
        material,
        has_power_device=bool(w.p.power_device),
        spool_remaining_g=remaining,
        bed_state=BED.state(job["printer"])["state"],
    )


async def _auto_gate(
    w: PrinterWatcher, job: dict[str, Any]
) -> tuple[bool, list[str], str | None]:
    """Everything a tap would otherwise vouch for: a human-cleared bed, a live check that agrees, a clean record of
    labelled checks, and the allowed hours. Returns (ok, reasons, snapshot of the live check)."""
    bc = w.p.bed_check
    if not w.p.auto_start:
        return False, [f"auto_start is off for {w.p.name}"], None
    pr = CFG.presence
    if pr and not pr.auto_start_when_away and presence.STATE["home"] is not True:
        why = "nobody is home" if presence.away() else "presence is unknown"
        return (
            False,
            [f"{why}: no unattended start (presence.auto_start_when_away)"],
            None,
        )
    if not bc:
        return False, [f"{w.p.name} has no bed_check configured"], None
    check = await w.check_bed()
    ok, reasons = policy.can_auto_start(
        BED.state(w.p.name)["state"],
        check,
        w.bed_history(),
        bc.min_agreements,
        w.p.auto_start_hours,
        datetime.now().astimezone(),
        w.check_skipped,
    )
    if not policy.finish_ok(
        w.p.finish_window, datetime.now().astimezone(), _total_est(job)
    ):
        ok = False
        reasons.append(f"would finish outside finish_window ({w.p.finish_window})")
    return ok, reasons, check.snapshot if check else None


@mcp.tool()
def bed_status(printer: str) -> dict[str, Any]:
    """Bed state (clear / occupied / unknown) and the bed check's record: labelled checks against the current
    empty-bed reference, how many agreed in a row, and whether auto_start could be considered."""
    w = _w(printer)
    hist = w.bed_history()
    streak = 0
    for c in hist:
        if not c.agrees:
            break
        streak += 1
    ref = w.reference_path
    bc = w.p.bed_check
    return {
        **BED.state(printer),
        "bed_check": bool(bc),
        "reference_captured_at": ref.stat().st_mtime if ref and ref.exists() else None,
        "labelled_checks": len(hist),
        "agreeing_in_a_row": streak,
        "min_agreements": bc.min_agreements if bc else None,
        "recent": [
            {"ts": c.ts, "label": c.label, "score": round(c.score, 4), "clear": c.clear}
            for c in hist[:5]
        ],
        "auto_start": w.p.auto_start,
        "auto_start_hours": w.p.auto_start_hours,
        "in_hours": policy.in_window(w.p.auto_start_hours, datetime.now().astimezone()),
        "pose": dataclasses.asdict(bc.pose) if bc and bc.pose else None,
        "at_pose": park.status(w.mr.state.get("toolhead", {}), bc.pose, w.rehomed_z)
        if bc and bc.pose
        else None,
        "rehome_y": bc.rehome_y if bc else False,
    }


@mcp.tool()
async def check_bed(printer: str) -> dict[str, Any]:
    """Run the bed check now (unlabelled; it does not change the bed state or the record). Score is the fraction of
    the bed region that differs from the empty-bed reference."""
    w = _w(printer)
    check = await w.check_bed()
    if check is None:
        raise ValueError(f"{printer}: no bed check possible: {w.check_skipped}")
    return {
        "score": round(check.score, 4),
        "threshold": w.p.bed_check.threshold if w.p.bed_check else None,
        "clear": check.clear,
        "snapshot_url": f"{CFG.public_url}/files/{check.snapshot}",
    }


@mcp.tool()
async def mark_bed_clear(printer: str, authorized_by: str) -> dict[str, Any]:
    """Record that the operator has emptied the bed. `authorized_by` must quote the operator saying so. Only a human
    can know this; never call it on your own inference or from a camera image."""
    if not authorized_by or len(authorized_by.strip()) < 8:
        raise ValueError("authorized_by must quote the operator")
    out = await _w(printer).mark_clear(f"chat: {authorized_by.strip()}")
    _chat_answer("BEDCLEAR", printer, "Bed cleared", printer, authorized_by)
    out["queue"] = await advance_queue(printer)
    return out


def _chat_answer(
    verb: str, arg: str, choice: str, what: str, quote: str, refused: str | None = None
) -> None:
    """An answer given in chat (through an MCP tool), kept under the inbox's Recent with the operator's quoted words,
    so it can be undone there like a tap."""
    inbox.remember(
        JOBS,
        {
            "at": time.time(),
            "action": f"PRINT_WARDEN_{verb}_{arg}",
            "verb": verb,
            "arg": arg,
            "via": "chat",
            "choice": choice,
            "title": f'{what} — "{quote.strip()[:120]}"',
            "refused": refused,
        },
    )


@mcp.tool()
async def capture_bed_reference(printer: str, authorized_by: str) -> dict[str, Any]:
    """Take a new empty-bed reference (e.g. after swapping the build plate) and mark the bed clear. The check's record
    restarts from zero against the new reference. `authorized_by` must quote the operator confirming the bed is empty."""
    if not authorized_by or len(authorized_by.strip()) < 8:
        raise ValueError("authorized_by must quote the operator")
    w = _w(printer)
    ref = await w.capture_reference()
    BED.set_state(
        printer, "clear", f"reference captured; chat: {authorized_by.strip()}"
    )
    return {"printer": printer, "reference": str(ref.name), "state": "clear"}


@mcp.tool()
def calibrate_bed_camera(
    printer: str, corners: list[list[float]], calibrated_by: str
) -> dict[str, Any]:
    """Tell the warden where the bed is in the bed camera's image, for the part-on-bed check after each print. Take a
    snapshot at the bed-check pose (get_snapshot), find the printable area's four corners in it, and give each as
    [u, v] fractions of the image width and height (0-1, from the top-left), in this order: front-left, front-right,
    back-right, back-left. Redo it if the camera moves. A record, not an action."""
    w = _w(printer)
    if not w.p.machine:
        raise ValueError(
            f"{printer} has no machine profile, so its bed size is unknown"
        )
    machine = slicer.flatten(slicer.search_dirs(CFG.slicer), "machine", w.p.machine)
    bed = checks.bed_rect(machine)
    pts = [(float(u), float(v)) for u, v in corners]
    footprint.calibration(pts, bed)
    JOBS.kv_set(
        f"bed_calibration:{printer}",
        json.dumps(
            {"corners": pts, "bed": bed, "by": calibrated_by, "at": time.time()}
        ),
    )
    return {"printer": printer, "bed_mm": bed, "corners": pts}


@mcp.tool()
async def footprint_check(job_id: str) -> dict[str, Any]:
    """Run the part-on-bed check for a finished job now: a fresh bed-check frame against the empty-bed reference,
    inside and outside where the job's first layer was drawn. Needs calibrate_bed_camera and a reference. The result
    is advisory; it is also kept on the job as `outcome_hint`."""
    job = JOBS.get(job_id)
    w = _w(job["printer"])
    check = await w.check_bed(None)
    if not check:
        raise ValueError(f"no bed-check frame: {w.check_skipped}")
    verdict = w.footprint_verdict(job, check)
    if verdict is None:
        raise ValueError(
            "calibrate_bed_camera first (and capture an empty-bed reference)"
        )
    return {
        "job_id": job_id,
        "footprint_changed": verdict.inside,
        "rest_of_bed_changed": verdict.outside,
        "hint": verdict.hint,
        "snapshot": f"{CFG.public_url}/files/{check.snapshot}",
    }


@mcp.tool()
async def list_spools() -> list[dict[str, Any]]:
    """Spools known to Spoolman (id, material, name, remaining grams). Edit spools in the Spoolman UI."""
    if not SPOOLMAN:
        raise ValueError("Spoolman is not configured")
    return await SPOOLMAN.spools()


@mcp.tool()
async def set_active_spool(printer: str, spool_id: int) -> dict[str, Any]:
    """Record which Spoolman spool is physically loaded on a printer. The start policy compares its material to the job.
    During a print, what it used so far comes off the spool that was on (`charged_to_previous`)."""
    _w(printer)
    if not SPOOLMAN:
        raise ValueError("Spoolman is not configured")
    spool = await SPOOLMAN.spool(spool_id)
    charged = await WATCHERS[printer].change_spool(spool_id)
    _set_loaded(printer, spool)
    return {"printer": printer, "active_spool": spool, "charged_to_previous": charged}


def _set_loaded(printer: str, spool: dict[str, Any]) -> None:
    JOBS.kv_set(f"active_spool:{printer}", str(spool["id"]))
    JOBS.kv_set(f"loaded_material:{printer}", spool["material"])


@mcp.tool()
async def loaded_material(printer: str) -> dict[str, Any]:
    """What the policy believes is loaded on a printer, and the active spool if Spoolman knows it."""
    sid = JOBS.kv_get(f"active_spool:{printer}")
    spool = await SPOOLMAN.spool(int(sid)) if (sid and SPOOLMAN) else None
    return {
        "printer": printer,
        "material": await _loaded(printer),
        "active_spool": spool,
    }


@mcp.tool()
async def send_model(
    filename: str, content: str, encoding: str = "text", sha256: str | None = None
) -> dict[str, Any]:
    """Store a model file sent in this call, so submit_job can print it by name. Nothing is sliced or started.
    `filename` ends in .scad, .stl or .3mf. `encoding` is "text" for OpenSCAD source or an ASCII STL, "base64" for a
    binary STL or a 3MF; gzip the file before the base64 to make it several times smaller (it is unpacked here).
    Prefer OpenSCAD source when you designed the part: it is the shortest, and the warden renders it. If you cannot
    run code, do not write base64 yourself; send text. `sha256` (of the file before gzip and base64) proves nothing
    changed on the way; pass it whenever you can compute it. One request holds about 4 MB. If you can run commands on
    the warden's network, request_upload is better for a binary STL, a 3MF or a large file.
    An incomplete file is refused. Returns `model` (the name for submit_job), bytes, sha256, `replaced` (a different
    file had this name) and, for an STL, `triangles` and `size_mm`: check those against the part you meant."""
    name = _model_name(filename)
    data = await asyncio.to_thread(
        inline_model.decode, content, encoding, MAX_MODEL_BYTES
    )
    return await asyncio.to_thread(_store_model, name, data, sha256)


def _store_model(name: str, data: bytes, sha256: str | None) -> dict[str, Any]:
    """Check a sent model and put it in the uploads; a refused one (ValueError) replaces nothing."""
    facts = inline_model.inspect(Path(name).suffix.lower(), data, sha256)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    dst = UPLOADS / name
    replaced = dst.exists() and dst.read_bytes() != data
    tmp = UPLOADS / f".{uuid.uuid4().hex}.part"
    try:
        tmp.write_bytes(data)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    return {"model": name, **facts, "replaced": replaced}


@dataclasses.dataclass(frozen=True)
class UploadLink:
    name: str
    sha256: str | None
    expires: float


# Open upload links by their random part. In memory: a restart closes them, and the caller asks for another.
UPLOAD_LINKS: dict[str, UploadLink] = {}
UPLOAD_LINK_S = 600


@mcp.tool()
async def request_upload(filename: str, sha256: str | None = None) -> dict[str, Any]:
    """A one-time link to upload one model file, for a caller that can run a command on the warden's network. The
    file does not pass through the conversation, so use this instead of send_model for a binary STL, a 3MF or
    anything large (up to 100 MB). Run the returned `curl` command where the file is; it needs no token. The link
    takes only `filename` (.stl, .scad or .3mf), works once and lasts 10 minutes; a refused upload can be retried on
    it. `sha256` of the file, when given, must match. The upload's reply has `model` (the name for submit_job),
    bytes, sha256, `replaced` and, for an STL, `triangles` and `size_mm`. If the warden cannot be reached from where
    you run commands, use send_model. Nothing is sliced or started."""
    name = _model_name(filename)
    now = time.time()
    for k in [k for k, v in UPLOAD_LINKS.items() if v.expires < now]:
        del UPLOAD_LINKS[k]
    key = secrets.token_urlsafe(24)
    UPLOAD_LINKS[key] = UploadLink(name, sha256, now + UPLOAD_LINK_S)
    url = f"{CFG.public_url}/upload/{key}"
    return {
        "model": name,
        "url": url,
        "curl": f"curl -sS -T {shlex.quote(name)} {shlex.quote(url)}",
        "expires_in_s": UPLOAD_LINK_S,
    }


@mcp.tool()
async def submit_job(
    printer: str,
    model: str,
    material: str,
    quality: str = "standard",
    name: str | None = None,
    overrides: dict[str, Any] | None = None,
    scad_defines: dict[str, Any] | None = None,
    copies: int = 1,
    orient: bool = False,
    offer: bool = True,
    use_spool_temps: bool = True,
    plate: int = 1,
    file: str | None = None,
) -> dict[str, Any]:
    """Slice a model and stage the gcode on a printer (not started). `printer` is a printer name or a location
    ("covington", "wyola"): the warden routes to the printer there with the right material loaded. `model` is a file name sent with
    send_model, request_upload or POSTed to /upload (STL, SCAD or 3MF), an http(s) URL of one, or a model page (Thingiverse, Printables, or any page
    linking model files; see model_page): with several files on the page, `file` names the one to print, and the
    page's title, author and license are kept on the job. A 3MF project is sliced whole (modifiers, negative parts,
    per-object settings) with this printer's settings loaded over it and every gcode setting of the project stripped;
    `plate` picks the plate (one job per plate). With copies or orient a 3MF is sliced as geometry only. `overrides` are OrcaSlicer process keys applied after the
    house rules (tree supports, no brim). `copies` arranges that many on one plate; `orient` lets Orca pick the
    orientation. The model is checked against the bed before slicing and the gcode after (extents, temperatures for
    the material); problems become blockers. With `offer` the job joins the printer's queue and is offered (phone tap,
    or auto_start) as soon as the printer is idle and its bed clear; otherwise it waits for request_start.
    With `use_spool_temps`, the loaded spool's nozzle/bed temperatures from Spoolman (when set and the material
    matches) replace the profile's. An identical earlier slice is reused from the cache. The result includes
    `history`: earlier jobs of the same model geometry with their settings and outcomes (see model_history).
    Returns the job with estimates, a preview URL, where it was routed and what the queue did with it."""
    return await _submit_job(
        printer=printer,
        model=model,
        material=material,
        quality=quality,
        name=name,
        overrides=overrides,
        scad_defines=scad_defines,
        copies=copies,
        orient=orient,
        offer=offer,
        use_spool_temps=use_spool_temps,
        plate=plate,
        file=file,
    )


async def _submit_job(
    printer: str,
    model: str,
    material: str,
    quality: str = "standard",
    name: str | None = None,
    overrides: dict[str, Any] | None = None,
    scad_defines: dict[str, Any] | None = None,
    copies: int = 1,
    orient: bool = False,
    offer: bool = True,
    use_spool_temps: bool = True,
    plate: int = 1,
    calibration: dict[str, Any] | None = None,
    file: str | None = None,
    source: intake.Page | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """The body of submit_job; `calibration` (a calibration tower spec) is set only by calibrate, `source` (the page
    an already-downloaded model came from) only by submit_split."""
    printer, routed = await _resolve_printer(printer, material)
    w = _w(printer)
    p = w.p
    mat, q = material.upper(), quality.lower()
    if not p.machine or mat not in p.filaments or q not in p.processes:
        raise ValueError(
            f"{printer} slicer config: machine={p.machine}, filaments={sorted(p.filaments)}, qualities={sorted(p.processes)}"
        )
    src, page = await _resolve_model(model, file)
    page = page or source
    stem = (name or src.stem).replace(" ", "_")
    if src.suffix.lower() == ".3mf" and plate != 1 and not name:
        stem += f"_plate{plate}"
    out = JOBDIR / printer / f"{time.strftime('%Y%m%d-%H%M%S')}_{stem}"
    out.mkdir(parents=True, exist_ok=True)
    stl = out / f"{stem}.stl"
    plate_warnings, project = await _model_stl(
        src, stl, scad_defines, plate, project_ok=copies == 1 and not orient
    )
    if src.suffix.lower() == ".3mf" and not project:
        plate_warnings.append(
            "copies/orient re-arrange the plate, so this 3MF was sliced as geometry only "
            "(modifiers and per-object settings not applied)"
        )
    model_hash = hashlib.sha256(stl.read_bytes()).hexdigest()[:16]
    fil_over, temp_note = (
        (await _spool_temps(printer, mat)) if use_spool_temps else ({}, None)
    )
    res = await slicer.slice_stl(
        CFG.slicer,
        stl,
        out,
        p.machine,
        p.processes[q],
        p.filaments[mat],
        overrides,
        park=p.bed_check.pose if p.bed_check else None,
        purge_zone=p.purge_zone,
        material=mat,
        copies=copies,
        orient=orient,
        filament_overrides=fil_over,
        cache_dir=CFG.storage_dir / "slice-cache",
        project=project,
        plate=plate,
        calibration=calibration,
    )
    history = _history(model_hash)
    before = _failed_before(model_hash, mat, q, overrides or {}) + _repeat_causes(
        printer
    )
    job = JOBS.create(
        printer=printer,
        name=stem,
        material=mat,
        quality=q,
        stl=str(stl),
        gcode=str(res.gcode),
        preview=str(res.preview) if res.preview else None,
        est_seconds=res.est_seconds,
        filament_g=res.filament_g,
        filament_m=res.filament_m,
        layers=res.layers,
        max_z=res.max_z,
        warnings=([temp_note] if temp_note else [])
        + before
        + plate_warnings
        + res.warnings,
        slice_blockers=res.blockers,
        copies=copies,
        offer=offer,
        model_hash=model_hash,
        overrides=overrides or {},
        orient=int(orient),
        calibration=calibration,
        source_url=page.source_url if page else None,
        source_title=page.title if page else None,
        author=page.author if page else None,
        license=page.license if page else None,
        batch_id=batch_id,
    )
    if res.cached:
        JOBS.note(job["id"], "slice reused from cache")
    remote = f"warden/{job['id']}_{stem}_{mat}.gcode"
    try:
        await moonraker.upload_gcode(p.moonraker, res.gcode, remote)
    except httpx.HTTPError as e:
        JOBS.transition(job["id"], "failed", f"upload failed: {e}", error=str(e))
        raise
    job = JOBS.transition(
        job["id"], "staged", f"uploaded to {printer} as {remote}", remote_name=remote
    )
    STORE.add(
        Event(
            printer,
            "job_staged",
            "info",
            f"Staged {stem} ({mat}, {q}) est {(job.get('est_seconds') or 0) // 60} min",
            {"job_id": job["id"]},
            alert=False,
        )
    )
    result = {
        **_job_public(job),
        "routed": routed,
        "cached": res.cached,
        "history": history,
    }
    if offer:
        result["queue"] = await advance_queue(printer)
    return result


async def _model_stl(
    src: Path,
    stl: Path,
    scad_defines: dict[str, Any] | None,
    plate: int,
    project_ok: bool = False,
) -> tuple[list[str], Path | None]:
    """The model as an STL at `stl` (SCAD rendered, a 3MF plate converted, an STL copied) and, for a 3MF when
    `project_ok`, the sanitized project to slice instead. Returns (warnings, project)."""
    if src.suffix.lower() == ".scad":
        await slicer.render_scad(CFG.slicer.openscad, src, stl, scad_defines)
        return [], None
    if src.suffix.lower() == ".3mf":
        conv = await asyncio.to_thread(threemf.to_stl, src, stl, plate, project_ok)
        if not project_ok:
            return conv.warnings, None
        clean = await asyncio.to_thread(
            threemf.sanitize, src, stl.with_suffix(".project.3mf")
        )
        multi = [w for w in conv.warnings if "plate=N" in w]
        return multi, clean.path
    stl.parent.mkdir(parents=True, exist_ok=True)
    stl.write_bytes(src.read_bytes())
    return [], None


def _where(where: str) -> list[str]:
    """Printer names for a location, "any", or comma-separated printer names."""
    key = where.lower()
    if key == "any":
        return list(WATCHERS)
    if "," in key or key in WATCHERS:
        names = [n.strip() for n in key.split(",") if n.strip()]
        for n in names:
            _w(n)
        return names
    names = [n for n, w in WATCHERS.items() if (w.p.location or "").lower() == key]
    if not names:
        raise ValueError(f"{where!r} is not a location, 'any' or printer names")
    return names


async def _eligible(
    names: list[str], mat: str, q: str, skipped: dict[str, str]
) -> dict[str, float]:
    """Printer -> seconds until it is free, for those with `mat` loaded, a `mat`/`q` profile and able to print; the
    rest go into `skipped` with the reason."""
    out: dict[str, float] = {}
    for n in names:
        p = _w(n).p
        loaded = (await _loaded(n) or "").upper()
        eta = _eta_free_s(n)
        if loaded != mat:
            skipped[n] = f"has {loaded or 'nothing'} loaded"
        elif not p.machine or mat not in p.filaments or q not in p.processes:
            skipped[n] = f"no {mat}/{q} profile"
        elif eta is None:
            skipped[n] = "cannot print right now"
        else:
            out[n] = eta
    return out


@mcp.tool()
async def submit_split(
    where: str,
    model: str,
    material: str,
    copies: int,
    quality: str = "standard",
    name: str | None = None,
    overrides: dict[str, Any] | None = None,
    scad_defines: dict[str, Any] | None = None,
    orient: bool = False,
    use_spool_temps: bool = True,
    plate: int = 1,
    file: str | None = None,
) -> dict[str, Any]:
    """Print `copies` of a model across several printers so they finish sooner. `where` is a location, "any", or
    printer names separated by commas; the candidates are those with `material` loaded, a profile for it and
    `quality`, and able to print. Each is sliced with one copy to time it (cached), copies go to whichever printer
    would finish its share soonest within what fits on its plate, and each share becomes an ordinary job via
    submit_job: queued, offered and started exactly like any other (tap or auto_start). Returns the plan (copies,
    expected finish per printer, the single-printer time it beats) and the jobs."""
    mat, q = material.upper(), quality.lower()
    names = _where(where)
    src, page = await _resolve_model(model, file)
    work = JOBDIR / "_split" / f"{time.strftime('%Y%m%d-%H%M%S')}_{src.stem}"
    stl = work / f"{src.stem}.stl"
    await _model_stl(src, stl, scad_defines, plate)
    dims = checks.stl_bounds(stl)
    cands: list[schedule.Candidate] = []
    skipped: dict[str, str] = {}
    eligible = await _eligible(names, mat, q, skipped)
    for n, eta in eligible.items():
        p = _w(n).p
        assert p.machine
        machine = slicer.flatten(slicer.search_dirs(CFG.slicer), "machine", p.machine)
        if checks.fit_problems(dims, machine, 1) and not orient:
            skipped[n] = "; ".join(checks.fit_problems(dims, machine, 1))
            continue
        per_plate = max(
            (
                k
                for k in range(1, 51)
                if orient or not checks.fit_problems(dims, machine, k)
            ),
            default=1,
        )
        fil_over, _ = (await _spool_temps(n, mat)) if use_spool_temps else ({}, None)
        one = await slicer.slice_stl(
            CFG.slicer,
            stl,
            work / n,
            p.machine,
            p.processes[q],
            p.filaments[mat],
            overrides,
            park=p.bed_check.pose if p.bed_check else None,
            purge_zone=p.purge_zone,
            material=mat,
            orient=orient,
            filament_overrides=fil_over,
            cache_dir=CFG.storage_dir / "slice-cache",
        )
        per_copy = (one.est_seconds or 0) * _correction(n)
        cands.append(
            schedule.Candidate(n, (eta or 0.0) + _prep_s(n), per_copy, per_plate)
        )
    if not cands:
        raise ValueError(f"no printer can take this: {skipped}")
    share = schedule.allocate(copies, cands)
    jobs = []
    for n, k in sorted(share.items()):
        jobs.append(
            await _submit_job(
                n,
                src.name,
                material,
                quality,
                source=page,
                name=f"{name or src.stem}_{n}",
                overrides=overrides,
                scad_defines=scad_defines,
                copies=k,
                orient=orient,
                use_spool_temps=use_spool_temps,
                plate=plate,
            )
        )
    return {
        "plan": schedule.plan_summary(share, cands, copies),
        "skipped": skipped,
        "jobs": jobs,
    }


ITEM_KEYS = {
    "model",
    "material",
    "quality",
    "plates",
    "copies",
    "file",
    "overrides",
    "name",
}


def _batch_units(item: dict[str, Any], src: Path, index: int) -> list[dict[str, Any]]:
    """One unit (a future job) per plate of an item: `plates` is a number, a list, or "all" for every plate of a 3MF."""
    unknown = set(item) - ITEM_KEYS
    if unknown or "model" not in item or "material" not in item:
        raise ValueError(
            f"item {index + 1}: needs model and material; allowed keys {sorted(ITEM_KEYS)}"
            + (f", not {sorted(unknown)}" if unknown else "")
        )
    plates = item.get("plates", 1)
    if plates == "all":
        plates = threemf.plate_numbers(src) if src.suffix.lower() == ".3mf" else [1]
    elif isinstance(plates, int):
        plates = [plates]
    if not isinstance(plates, list) or not all(isinstance(n, int) for n in plates):
        raise ValueError(f'item {index + 1}: plates is a number, a list or "all"')
    base = (item.get("name") or src.stem).replace(" ", "_")
    return [
        {
            "key": f"{index + 1}.{n}",
            "model": src.name,
            "material": str(item["material"]).upper(),
            "quality": str(item.get("quality") or "standard").lower(),
            "plate": n,
            "copies": int(item.get("copies") or 1),
            "overrides": item.get("overrides"),
            "name": base + (f"_plate{n}" if len(plates) > 1 or n != 1 else ""),
        }
        for n in plates
    ]


async def _stock_warnings(jobs: list[dict[str, Any]]) -> list[str]:
    """Per material the batch uses: whether Spoolman's stock covers it on top of the rest of the queue."""
    if not SPOOLMAN:
        return []
    need: dict[str, float] = {}
    for j in jobs:
        need[j["material"]] = need.get(j["material"], 0.0) + float(
            j.get("filament_g") or 0
        )
    try:
        spools = await SPOOLMAN.spools()
    except httpx.HTTPError as e:
        return [f"Spoolman unreadable, stock not checked: {e or type(e).__name__}"]
    ours = {j["id"] for j in jobs}
    queued = [j for j in JOBS.list(None, 500, upkeep.QUEUED) if j["id"] not in ours]
    out = []
    for m, g in sorted(need.items()):
        have = sum(
            float(sp.get("remaining_g") or 0)
            for sp in spools
            if not sp.get("archived") and sp.get("material") == m
        )
        rest = sum(
            float(j.get("filament_g") or 0) for j in queued if j["material"] == m
        )
        if have - rest < g:
            out.append(
                f"{m}: the batch needs {g:.0f} g; Spoolman has {have:.0f} g, "
                f"{max(0.0, have - rest):.0f} g after the rest of the queue"
            )
    return out


@mcp.tool()
async def submit_batch(
    where: str,
    items: list[dict[str, Any]],
    name: str | None = None,
    save_as: str | None = None,
    use_spool_temps: bool = True,
) -> dict[str, Any]:
    """Queue several prints as one batch across the printers at `where` (a location, "any", or printer names). Each
    item is {model, material, quality?, plates?, copies?, file?, overrides?, name?}; `plates: "all"` makes one job
    per plate of a 3MF project. Every job is timed on each printer that can take it (material loaded, profile, fits),
    then the longest go first, each to the printer that would finish it soonest. Each job is ordinary: queued,
    offered and started by tap or auto_start, one at a time. Returns the plan, when each printer should be done,
    whether Spoolman's stock covers the batch, and the batch id for batch_status. `save_as` keeps the items for
    queue_saved_batch."""
    if not items:
        raise ValueError("a batch needs at least one item")
    names = _where(where)
    units: list[dict[str, Any]] = []
    pages: dict[str, intake.Page | None] = {}
    for i, item in enumerate(items):
        src, page = await _resolve_model(str(item.get("model", "")), item.get("file"))
        pages[src.name] = page
        units += _batch_units(item, src, i)
    work = JOBDIR / "_batch" / time.strftime("%Y%m%d-%H%M%S")
    skipped: dict[str, str] = {}
    free: dict[str, float] = {}
    durations: dict[str, dict[str, float]] = {}
    for u in units:
        eligible = await _eligible(names, u["material"], u["quality"], skipped)
        free.update(eligible)
        stl = work / u["key"] / "model.stl"
        _, project = await _model_stl(
            UPLOADS / u["model"], stl, None, u["plate"], project_ok=u["copies"] == 1
        )
        dims = checks.stl_bounds(stl)
        durations[u["key"]] = {}
        for n in eligible:
            p = _w(n).p
            assert p.machine
            machine = slicer.flatten(
                slicer.search_dirs(CFG.slicer), "machine", p.machine
            )
            if checks.fit_problems(dims, machine, u["copies"]):
                continue
            fil_over, _ = (
                (await _spool_temps(n, u["material"]))
                if use_spool_temps
                else ({}, None)
            )
            timed = await slicer.slice_stl(
                CFG.slicer,
                stl,
                work / u["key"] / n,
                p.machine,
                p.processes[u["quality"]],
                p.filaments[u["material"]],
                u["overrides"],
                park=p.bed_check.pose if p.bed_check else None,
                purge_zone=p.purge_zone,
                material=u["material"],
                copies=u["copies"],
                filament_overrides=fil_over,
                cache_dir=CFG.storage_dir / "slice-cache",
                project=project,
                plate=u["plate"],
            )
            durations[u["key"]][n] = (timed.est_seconds or 0) * _correction(
                n
            ) + _prep_s(n)
    homeless = [k for k, d in durations.items() if not d]
    if homeless:
        raise ValueError(
            f"no printer can take job(s) {homeless}: {skipped or 'they do not fit any plate'}"
        )
    placed, done_in = schedule.assign(durations, free)
    batch_id = uuid.uuid4().hex[:8]
    label = name or f"batch-{batch_id}"
    jobs = []
    for u in sorted(
        units, key=lambda u: (placed[u["key"]], -durations[u["key"]][placed[u["key"]]])
    ):
        jobs.append(
            await _submit_job(
                placed[u["key"]],
                u["model"],
                u["material"],
                u["quality"],
                name=u["name"],
                overrides=u["overrides"],
                copies=u["copies"],
                use_spool_temps=use_spool_temps,
                plate=u["plate"],
                source=pages.get(u["model"]),
                batch_id=batch_id,
            )
        )
    JOBS.kv_set(
        f"batch:{batch_id}",
        json.dumps(
            {"name": label, "created": time.time(), "where": where, "items": items}
        ),
    )
    if save_as:
        _save_batch(save_as, where, items)
    return {
        "batch_id": batch_id,
        "name": label,
        "plan": [
            {
                "job_id": j["id"],
                "name": j["name"],
                "printer": j["printer"],
                "est_seconds": j.get("est_seconds"),
            }
            for j in jobs
        ],
        "printers_done_in_s": {p: round(v) for p, v in done_in.items()},
        "skipped": skipped,
        "stock": await _stock_warnings(jobs),
        "jobs": jobs,
    }


def _save_batch(name: str, where: str, items: list[dict[str, Any]]) -> None:
    for i, item in enumerate(items):
        if set(item) - ITEM_KEYS or "model" not in item or "material" not in item:
            raise ValueError(
                f"item {i + 1}: needs model and material; allowed keys {sorted(ITEM_KEYS)}"
            )
    JOBS.kv_set(f"saved_batch:{name}", json.dumps({"where": where, "items": items}))


@mcp.tool()
def batch_status(batch_id: str) -> dict[str, Any]:
    """A batch's jobs with their state, how many are done, and the time and filament still to go."""
    meta = JOBS.kv_get(f"batch:{batch_id}")
    jobs = JOBS.by_batch(batch_id)
    if not meta and not jobs:
        raise KeyError(f"no batch {batch_id}")
    info = json.loads(meta) if meta else {}
    finished = [j for j in jobs if j["state"] in ("done", "failed", "skipped")]
    left = [j for j in jobs if j not in finished]
    return {
        "batch_id": batch_id,
        "name": info.get("name"),
        "done": sum(1 for j in jobs if j["state"] == "done"),
        "failed": sum(1 for j in jobs if j["state"] == "failed"),
        "total": len(jobs),
        "remaining_s": round(
            sum(
                _corrected_est(j) if j["state"] == "printing" else _total_est(j)
                for j in left
            )
        ),
        "remaining_g": round(sum(float(j.get("filament_g") or 0) for j in left)),
        "jobs": [
            {
                k: j.get(k)
                for k in (
                    "id",
                    "name",
                    "printer",
                    "material",
                    "state",
                    "est_seconds",
                    "outcome",
                )
            }
            for j in jobs
        ],
    }


@mcp.tool()
def save_batch(name: str, where: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep a set of prints ("the usual set") to queue again with queue_saved_batch; items as in submit_batch."""
    _save_batch(name, where, items)
    return {"saved": name, "items": len(items)}


@mcp.tool()
def list_saved_batches() -> dict[str, Any]:
    """Saved batches with where they print and their items."""
    return {
        k.split(":", 1)[1]: json.loads(v)
        for k, v in JOBS.kv_prefix("saved_batch:").items()
    }


@mcp.tool()
async def queue_saved_batch(name: str, where: str | None = None) -> dict[str, Any]:
    """Queue a saved batch again (optionally somewhere else); the same as submit_batch with its items."""
    raw = JOBS.kv_get(f"saved_batch:{name}")
    if not raw:
        raise KeyError(f"no saved batch {name!r}; see list_saved_batches")
    saved = json.loads(raw)
    return await submit_batch(where or saved["where"], saved["items"], name=name)


@mcp.tool()
def delete_saved_batch(name: str) -> dict[str, Any]:
    """Forget a saved batch (jobs already queued from it stay)."""
    if not JOBS.kv_delete(f"saved_batch:{name}"):
        raise KeyError(f"no saved batch {name!r}")
    return {"deleted": name}


@mcp.tool()
async def model_page(url: str) -> dict[str, Any]:
    """What a model page offers before printing from it: title, author, license and its .stl/.3mf/.scad files
    (name, size). Thingiverse needs THINGIVERSE_TOKEN; Printables is read through the site's own, unofficial API; any
    other page is searched for links to model files. Pass the page to submit_job with `file` naming one."""
    return (await _model_page(url)).public()


async def advance_queue(printer: str) -> dict[str, Any]:
    """Offer the next job when the printer can take one: idle (or powered off with a power device), bed not
    occupied, no request already waiting, no start in flight. The first offered, unblocked staged job is tried with
    auto_start where enabled, else sent to the phone. One offer at a time; a Skip or an expiry offers nothing."""
    w = _w(printer)
    st = w.status()
    idle = st.get("state") in policy.IDLE_STATES and (
        st.get("klippy") == "ready" or bool(w.p.power_device)
    )
    if w.start_lock.locked():
        return {"action": "none", "why": "a start is in flight"}
    if JOBS.list(printer, 1, ("awaiting_approval", "approved", "printing")):
        return {
            "action": "none",
            "why": "a job is already waiting, starting or printing",
        }
    if not st.get("moonraker_connected") or not idle:
        return {
            "action": "none",
            "why": f"printer is {st.get('state') or st.get('klippy')}",
        }
    if BED.state(printer)["state"] == "occupied":
        return {"action": "none", "why": "bed not cleared"}
    queue = [j for j in JOBS.queue(printer) if j["offer"]]
    head = next((j for j in queue if not j["slice_blockers"]), None)
    if not head:
        why = "queue empty" if not queue else "every queued job has slice blockers"
        return {"action": "none", "why": why}
    if CFG.plan_offers:
        now = time.time()
        at, wait = plan.slot(
            _lane(printer, now, await _prices(now)), now, _total_est(head)
        )
        if at is not None and at > now + 60:
            JOBS.kv_set(f"plan_hold:{printer}", str(at))
            return {
                "action": "none",
                "why": f"planned for {datetime.fromtimestamp(at).astimezone():%a %H:%M}: {wait}",
                "job_id": head["id"],
            }
        JOBS.kv_delete(f"plan_hold:{printer}")
    pr = CFG.presence
    if pr and pr.away_offer_max_hours is not None and presence.away():
        est_h = _total_est(head) / 3600
        if est_h > pr.away_offer_max_hours:
            return {
                "action": "none",
                "why": f"nobody is home: {head['name']} runs {est_h:.1f} h, over presence.away_offer_max_hours "
                f"({pr.away_offer_max_hours:g})",
                "job_id": head["id"],
            }
    if CFG.cheap_power and HA:
        cp = CFG.cheap_power
        est = _corrected_est(head)
        kw = energy.average_kw(JOBS.since(time.time() - 90 * 86400, printer))
        hold = schedule.power_hold(
            est,
            await HA.state(cp.entity),
            cp.max_price,
            cp.min_hours,
            kwh=est / 3600 * kw if kw else None,
            min_kwh=cp.min_kwh,
        )
        if hold:
            JOBS.kv_set(f"power_hold:{printer}", "1")
            return {"action": "none", "why": hold, "job_id": head["id"]}
    JOBS.kv_set(f"power_hold:{printer}", "0")
    if w.p.auto_start:
        try:
            res = await _start(head["id"], "auto", via_auto=True)
        except httpx.HTTPError as e:
            res = {"started": False, "blockers": [f"start failed: {moonraker.why(e)}"]}
        if res["started"]:
            return {"action": "auto_started", "job_id": head["id"]}
        auto_why = res["blockers"]
    else:
        auto_why = None
    if not HA:
        return {
            "action": "none",
            "why": "no Home Assistant to ask the operator",
            "job_id": head["id"],
        }
    req = await request_start(head["id"])
    if not req["notification_sent"]:
        JOBS.transition(head["id"], "staged", "offer not delivered; back in the queue")
        return {
            "action": "none",
            "why": "phone notification failed",
            "job_id": head["id"],
        }
    out = {"action": "offered", "job_id": head["id"]}
    if auto_why:
        out["auto_start_refused"] = auto_why
    return out


@mcp.tool()
def queue(printer: str) -> list[dict[str, Any]]:
    """A printer's staged jobs in offer order: position, whether the warden will offer it, estimates, slice blockers."""
    _w(printer)
    return [
        {
            "position": i,
            "job_id": j["id"],
            "name": j["name"],
            "material": j["material"],
            "est_human": _job_public(j).get("est_human"),
            "offer": j["offer"],
            "slice_blockers": j["slice_blockers"],
        }
        for i, j in enumerate(JOBS.queue(printer))
    ]


@mcp.tool()
def move_job(job_id: str, position: int) -> list[dict[str, Any]]:
    """Move a staged job to `position` (0 = next) in its printer's queue. Returns the new queue."""
    job = JOBS.get(job_id)
    if job["state"] != "staged":
        raise ValueError(f"job is {job['state']}; only staged jobs are queued")
    order = [j for j in JOBS.queue(job["printer"]) if j["id"] != job_id]
    order.insert(max(0, min(position, len(order))), job)
    for i, j in enumerate(order):
        JOBS.note(j["id"], f"queue position {i}", queue_pos=float(i))
    return queue(job["printer"])


@mcp.tool()
async def offer_next(printer: str) -> dict[str, Any]:
    """Offer the head of the queue now if the printer can take it (see submit_job's `offer`)."""
    return await advance_queue(printer)


@mcp.tool()
def waive_blockers(job_id: str, authorized_by: str) -> dict[str, Any]:
    """Clear a job's slice-check blockers after the operator has seen them and still wants it printed. `authorized_by`
    must quote the operator; the waived blockers stay in the job log."""
    if not authorized_by or len(authorized_by.strip()) < 8:
        raise ValueError("authorized_by must quote the operator")
    job = JOBS.get(job_id)
    if not job["slice_blockers"]:
        return _job_public(job)
    note = f"waived {job['slice_blockers']} (chat: {authorized_by.strip()})"
    return _job_public(JOBS.note(job_id, note, slice_blockers=[]))


async def _spool_temps(
    printer: str, material: str
) -> tuple[dict[str, Any], str | None]:
    """Filament overrides from the active spool when it holds this material: its calibrated values (temperature,
    flow ratio, pressure advance) where the warden recorded them, else Spoolman's temperatures."""
    sid = JOBS.kv_get(f"active_spool:{printer}")
    if not (sid and SPOOLMAN):
        return {}, None
    try:
        spool = await SPOOLMAN.spool(int(sid))
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.warning("spoolman lookup failed: %s", e)
        return {}, None
    if spool["material"] != material:
        return {}, None
    over: dict[str, Any] = {}
    tuned = spool.get("tuning") or {}
    nozzle, bed = (
        tuned.get("nozzle_temp") or spool.get("extruder_temp"),
        spool.get("bed_temp"),
    )
    if flow := tuned.get("flow_ratio"):
        over["filament_flow_ratio"] = [str(flow)]
    if (pa := tuned.get("pressure_advance")) is not None:
        over["enable_pressure_advance"] = ["1"]
        over["pressure_advance"] = [str(pa)]
    if nozzle:
        over["nozzle_temperature"] = over["nozzle_temperature_initial_layer"] = [
            str(int(nozzle))
        ]
    if bed:
        for plate in (
            "hot_plate_temp",
            "cool_plate_temp",
            "eng_plate_temp",
            "textured_plate_temp",
        ):
            over[plate] = over[f"{plate}_initial_layer"] = [str(int(bed))]
    if not over:
        return {}, None
    return (
        over,
        f"from spool {sid}: nozzle {nozzle or 'profile'}, bed {bed or 'profile'}"
        + (f", flow {flow}" if flow else "")
        + (f", pressure advance {pa}" if pa is not None else ""),
    )


REPEAT_DAYS = 14


def _repeat_causes(printer: str, days: float = REPEAT_DAYS) -> list[str]:
    """A Klipper error cause seen twice or more on this printer lately, with what to check."""
    counts: dict[str, int] = {}
    for j in JOBS.since(time.time() - days * 86400, printer):
        cause = j.get("failure_cause")
        if cause and cause != "unknown" and not calibration.is_test(j):
            counts[cause] = counts.get(cause, 0) + 1
    return [
        f"{printer} stopped with '{failures.label(c)}' {n} times in {days:g} days: {failures.HINTS.get(c, '')}"
        for c, n in sorted(counts.items())
        if n >= 2
    ]


def _failed_before(
    model_hash: str, material: str, quality: str, overrides: dict[str, Any]
) -> list[str]:
    """Advisory, one line: earlier prints of this geometry with the same material, quality and overrides that failed,
    newest first, each by its cause. Sign-off cubes count (sign-off checks this warning); fault tests do not."""
    failed = [
        j
        for j in JOBS.by_model(model_hash)
        if j["state"] in ("done", "failed")
        and outcome.failed(j)
        and not calibration.is_fault(j)
        and j["material"] == material
        and j["quality"] == quality
        and (j["overrides"] or {}) == overrides
    ]
    if not failed:
        return []
    failed.sort(key=lambda j: -(j.get("finished_at") or j.get("created") or 0))
    causes = ", ".join(
        f"{failures.label(outcome.reason(j))} ({j['id']} on {j['printer']})"
        for j in failed[:3]
    )
    more = f" and {len(failed) - 3} more" if len(failed) > 3 else ""
    return [
        f"this model failed before with these settings: {causes}{more}; see model_history"
    ]


def _history(model_hash: str) -> dict[str, Any]:
    jobs = [
        j
        for j in JOBS.by_model(model_hash)
        if j["state"] in ("done", "failed", "printing")
    ]
    finished = [j for j in jobs if j["state"] != "printing"]
    done = [j for j in finished if not outcome.failed(j)]
    last_ok = done[0] if done else None
    return {
        "prints": len(jobs),
        "done": len(done),
        "failed": sum(1 for j in finished if outcome.failed(j)),
        "last_success": {
            k: last_ok[k]
            for k in (
                "id",
                "printer",
                "material",
                "quality",
                "overrides",
                "copies",
                "orient",
            )
        }
        if last_ok
        else None,
    }


@mcp.tool()
def model_history(model: str) -> dict[str, Any]:
    """Earlier jobs of a model: by uploaded file name (matched on geometry, so a renamed copy still counts) or job id.
    Each entry has the settings used and how it ended, so a print that worked can be repeated with the same settings
    and one that failed is not retried blindly. Nothing is applied automatically."""
    try:
        h = JOBS.get(model)["model_hash"]
    except KeyError:
        path = UPLOADS / _model_name(model)
        if path.suffix.lower() != ".stl" or not path.exists():
            raise ValueError(
                f"{model!r} is not a job id or an uploaded STL (look up a 3MF or SCAD model by job id)"
            ) from None
        h = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    if not h:
        return {"model_hash": None, "jobs": []}
    return {
        "model_hash": h,
        **_history(h),
        "jobs": [
            {
                k: j[k]
                for k in (
                    "id",
                    "created",
                    "printer",
                    "material",
                    "quality",
                    "overrides",
                    "copies",
                    "orient",
                    "state",
                    "est_seconds",
                    "started_at",
                    "finished_at",
                    "error",
                    "outcome",
                    "outcome_reason",
                )
            }
            for j in JOBS.by_model(h)
        ],
    }


@mcp.tool()
def print_history(
    printer: str | None = None, days: int = 30, state: str | None = None
) -> list[dict[str, Any]]:
    """Finished and running jobs from the last `days`, newest first: settings, estimate (Orca's and corrected),
    actual print time, grams, cost, how it ended and where the model came from (page, author, license)."""
    rows = JOBS.since(time.time() - days * 86400, printer)
    keep = (
        "id",
        "created",
        "printer",
        "name",
        "material",
        "quality",
        "copies",
        "state",
        "est_seconds",
        "print_duration_s",
        "grams_used",
        "cost",
        "error",
        "outcome",
        "outcome_reason",
        "outcome_hint",
        "failure_cause",
        "failure_detail",
        "started_at",
        "finished_at",
        "source_url",
        "author",
        "license",
        "energy_kwh",
        "energy_cost",
        "energy_estimated",
    )
    wanted = (state,) if state else ("printing", "done", "failed")
    return [{k: j.get(k) for k in keep} for j in reversed(rows) if j["state"] in wanted]


@mcp.tool()
def printer_stats(days: int = 90) -> dict[str, Any]:
    """From the last `days` of jobs: how Orca's estimates compare with real print times (and the correction each
    printer's ETAs now use), `prep_s` (each printer's usual heating and probing time, added to its ETAs), failure rates by printer / material / quality with the commonest reasons, prints,
    hours, grams, filament cost, kWh and energy cost per month, and per metered printer its kWh, mean draw while
    printing, mean heat-up and energy cost."""
    rows = [
        j for j in JOBS.since(time.time() - days * 86400) if not calibration.is_fault(j)
    ]
    real = [j for j in rows if not calibration.is_signoff(j)]
    return {
        "estimate_accuracy": stats.estimate_accuracy(rows),
        "eta_correction": {n: _correction(n) for n in WATCHERS},
        "prep_s": {n: _prep_s(n) for n in WATCHERS},
        "by_printer": stats.outcomes(real, "printer"),
        "by_material": stats.outcomes(real, "material"),
        "by_quality": stats.outcomes(real, "quality"),
        "klipper_errors": stats.failure_causes(real),
        "monthly": stats.monthly(rows),
        "energy": stats.energy(rows),
    }


@mcp.tool()
def list_jobs(printer: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Recent jobs, newest first, with state (sliced/staged/awaiting_approval/approved/printing/done/failed/skipped)."""
    return [_job_public(j) for j in JOBS.list(printer, limit)]


@mcp.tool()
async def job_status(job_id: str) -> dict[str, Any]:
    """One job with its full transition log and the current start-policy verdict."""
    job = JOBS.get(job_id)
    ok, reasons = await _policy(job)
    return {**_job_public(job), "log": job["log"], "can_start": ok, "blockers": reasons}


@mcp.tool()
async def request_start(job_id: str) -> dict[str, Any]:
    """Ask the operator to start a staged job: sends a phone notification with Start / Skip buttons. The warden starts the
    print only when Start is tapped within the approval TTL and the deterministic policy passes at that moment."""
    job = JOBS.get(job_id)
    if job["state"] not in ("staged", "awaiting_approval"):
        raise ValueError(f"job is {job['state']}; only staged jobs can be offered")
    ok, reasons = await _policy(job)
    preview = _job_public(job).get("preview_url")
    body = (
        f"{job['name']} on {job['printer']} — {job['material']} {job['quality']}, est {_job_public(job).get('est_human')}, "
        f"{job.get('filament_g') or '?'} g. Valid {CFG.approval_ttl_minutes:.0f} min."
    )
    window = _w(job["printer"]).p.finish_window
    if window and not policy.finish_ok(
        window, datetime.now().astimezone(), _total_est(job)
    ):
        done = datetime.now().astimezone() + timedelta(seconds=_total_est(job))
        body += f" Finishes ~{done:%H:%M}, outside {window}."
    if not ok:
        body += " — BLOCKED: " + "; ".join(reasons)
    sent = bool(
        HA
        and await HA.notify_actionable(
            "Start print?",
            body,
            [
                (f"PRINT_WARDEN_START_{job_id}", "Start"),
                (f"PRINT_WARDEN_SKIP_{job_id}", "Skip"),
            ],
            image=preview,
            tag=f"print_warden_{job_id}",
            persistent=True,
        )
    )
    note = "asked via phone notification" if sent else "notification failed"
    asked = time.time()
    if job["state"] == "awaiting_approval":
        job = JOBS.note(job_id, note, approval_requested_at=asked)
    else:
        job = JOBS.transition(
            job_id, "awaiting_approval", note, approval_requested_at=asked
        )
    return {
        **_job_public(job),
        "notification_sent": sent,
        "policy_ok": ok,
        "blockers": reasons,
    }


@mcp.tool()
async def start_print(job_id: str, authorized_by: str) -> dict[str, Any]:
    """Start a staged job now. `authorized_by` must quote the permission the operator gave in chat (it is recorded in the
    job log); the deterministic policy still has to pass. Use request_start for the tap-to-start path instead."""
    if not authorized_by or len(authorized_by.strip()) < 8:
        raise ValueError("authorized_by must quote the operator's permission")
    res = await _start(job_id, f"chat: {authorized_by.strip()}")
    _chat_answer(
        "START",
        job_id,
        "Start",
        f"{res['name']} on {res['printer']}",
        authorized_by,
        None if res["started"] else "start refused: " + "; ".join(res["blockers"]),
    )
    return res


@mcp.tool()
async def skip_job(job_id: str, reason: str = "") -> dict[str, Any]:
    """Mark a staged or awaiting job as skipped. Never touches a running print."""
    out = await _skip_job(job_id, reason)
    _chat_answer(
        "SKIP",
        job_id,
        "Skip",
        f"{out['name']} on {out['printer']}",
        reason or "skipped in chat",
    )
    return out


async def _skip_job(job_id: str, reason: str = "") -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job["state"] == "printing":
        raise ValueError(
            "job is printing; cancelling a running print is a human action"
        )
    if HA and job["state"] == "awaiting_approval":
        await HA.clear_notification(f"print_warden_{job_id}")
    return _job_public(JOBS.transition(job_id, "skipped", reason or "skipped"))


async def _start(
    job_id: str, authorized_by: str, via_tap: bool = False, via_auto: bool = False
) -> dict[str, Any]:
    """The one start path. The printer's start_lock serialises it, so a second tap or chat consent waits and then
    finds the job already printing; a tap must answer a request still inside the approval TTL; an unattended start
    must pass the auto gate as well as the policy."""
    w = _w(JOBS.get(job_id)["printer"])
    snapshot = None
    async with w.start_lock:
        job = JOBS.get(job_id)
        if via_auto:
            auto_ok, why, snapshot = await _auto_gate(w, job)
            if not auto_ok:
                JOBS.note(job_id, f"auto start refused: {'; '.join(why)}")
                return {**_job_public(job), "started": False, "blockers": why}
            hist = w.bed_history()
            authorized_by = f"auto: bed check clear, {len(hist)} labelled checks agree"
        if via_tap:
            refusal = None
            if job["state"] != "awaiting_approval":
                refusal = f"job is {job['state']}, not awaiting approval"
            elif policy.approval_expired(job, time.time(), CFG.approval_ttl_minutes):
                refusal = "approval request expired; request_start again"
                job = JOBS.transition(job_id, "staged", f"tap refused: {refusal}")
            if refusal:
                JOBS.note(job_id, f"start refused ({authorized_by}): {refusal}")
                return {**_job_public(job), "started": False, "blockers": [refusal]}
        ok, reasons = await _policy(job)
        if not ok:
            JOBS.note(job_id, f"start refused ({authorized_by}): {'; '.join(reasons)}")
            return {**_job_public(job), "started": False, "blockers": reasons}
        sid = JOBS.kv_get(f"active_spool:{job['printer']}")
        JOBS.transition(
            job_id,
            "approved",
            authorized_by + (f"; spool {sid}" if sid else ""),
            authorized_by=authorized_by,
            spool_id=int(sid) if sid else None,
        )
        try:
            if w.p.power_device and w.status().get("klippy") != "ready":
                up, steps = await moonraker.bring_up(w.p.moonraker, w.p.power_device)
                if not up:
                    JOBS.transition(job_id, "staged", "; ".join(steps))
                    if HA:
                        await HA.alert(
                            job["printer"],
                            "warning",
                            "printer would not come up",
                            "; ".join(steps),
                        )
                    return {
                        **_job_public(JOBS.get(job_id)),
                        "started": False,
                        "blockers": steps,
                    }
                JOBS.note(job_id, "; ".join(steps))
            await moonraker.start_print(w.p.moonraker, job["remote_name"])
        except httpx.HTTPError as e:
            JOBS.transition(job_id, "staged", f"start failed: {moonraker.why(e)}")
            raise
        job = JOBS.get(job_id)
        if job["state"] != "printing":
            job = JOBS.transition(
                job_id, "printing", "print/start sent", started_at=time.time()
            )
    STORE.add(
        Event(
            job["printer"],
            "job_started",
            "info",
            f"Started {job['name']} ({authorized_by})",
            {"job_id": job_id},
            alert=True,
        )
    )
    if HA:
        await HA.clear_notification(f"print_warden_{job_id}")
        await HA.alert(
            job["printer"],
            "warning" if via_auto else "info",
            "print auto-started" if via_auto else "print started",
            f"{job['name']} started ({authorized_by})",
            f"{CFG.public_url}/files/{snapshot}" if snapshot else None,
        )
    return {**_job_public(job), "started": True, "blockers": []}


async def _on_ha_action(
    action: str, data: dict[str, Any], via: str = "phone tap"
) -> str | None:
    """One tap, from the phone or the web inbox (`via` says which, in the job log). The prompt it answers leaves the
    inbox; answered in the inbox, it is withdrawn from the phone too. The answer is kept for the inbox's Recent list.
    Returns why a start, cancel, pause or resume was refused, or the error, for the inbox to show."""
    prompts = inbox.answered(JOBS, action)
    if via != "phone tap" and HA:
        for p in prompts:
            await HA.clear_notification(p["tag"])
    at = time.time()
    refused = await _handle_action(action, data, via)
    verb, _, arg = action.removeprefix("PRINT_WARDEN_").partition("_")
    button = next(
        (a[1] for p in prompts for a in p.get("actions") or [] if a[0] == action), None
    )
    inbox.remember(
        JOBS,
        {
            "at": at,
            "action": action,
            "verb": verb,
            "arg": arg,
            "via": via,
            "choice": button or _label(verb, arg),
            "title": prompts[0]["title"] if prompts else None,
            "refused": refused,
        },
    )
    return refused


async def _handle_action(action: str, data: dict[str, Any], via: str) -> str | None:
    verb, _, job_id = action.removeprefix("PRINT_WARDEN_").partition("_")
    try:
        if verb == "START":
            res = await _start(job_id, via, via_tap=True)
            if not res["started"]:
                if HA:
                    await HA.alert(
                        JOBS.get(job_id)["printer"],
                        "warning",
                        "start refused",
                        "; ".join(res["blockers"]),
                    )
                return "start refused: " + "; ".join(res["blockers"])
        elif verb == "REOFFER":
            await request_start(job_id)
        elif verb == "SKIP":
            JOBS.transition(job_id, "skipped", via)
        elif verb == "BEDCLEAR":
            await _w(job_id).mark_clear(via)
            await advance_queue(job_id)
        elif verb == "FIRSTLAYER":
            JOBS.note(job_id, f"first layers look good ({via})")
        elif verb == "OUTCOME":
            await _on_outcome_tap(job_id, via)
        elif verb == "WEIGH":
            gross = float(
                str(data.get("reply_text") or "").strip().lower().removesuffix("g")
            )
            res = await weigh_spool(
                job_id, gross, "phone reply" if via == "phone tap" else via
            )
            if HA:
                await HA.alert(
                    res.get("printer") or "warden",
                    "warning" if res["flag"] else "info",
                    f"{res['code']} weighed",
                    f"{res['remaining_g']:.0f} g left (counted {res['counted_g']:.0f} g)."
                    + (f" {res['flag']}" if res["flag"] else ""),
                )
        elif verb == "WEIGHTOK":
            sid = int(job_id)
            JOBS.kv_set(f"weight_ok:{sid}", json.dumps({"t": time.time(), "by": via}))
            if HA:
                await HA.clear_notification(_upkeep_tag(f"weigh:{sid}"))
        elif verb == "REPRINT":
            await reprint(job_id, via)
            if HA:
                await HA.clear_notification(outcome.tag(job_id))
        elif verb == "CALIB":
            await _on_calibration_tap(job_id, via)
        elif verb == "MAINT":
            printer, _, item = job_id.partition(":")
            record_maintenance(printer, item, via)
            if HA:
                await HA.clear_notification(_upkeep_tag(f"maint:{printer}:{item}"))
        elif verb == "DRIED":
            record_dried(int(job_id), via)
            if HA:
                await HA.clear_notification(_upkeep_tag(f"dry:{job_id}"))
        elif verb == "VALIDATE":
            pid, _, idx = job_id.partition(":")
            prompt = json.loads(JOBS.kv_get(f"operator_prompt:{pid}") or "{}")
            choices = prompt.get("choices") or []
            if idx.isdigit() and int(idx) < len(choices):
                JOBS.kv_set(
                    f"operator_answer:{pid}",
                    json.dumps(
                        {
                            "choice": choices[int(idx)],
                            "note": str(data.get("reply_text") or "").strip() or None,
                            "at": time.time(),
                        }
                    ),
                )
                if HA:
                    await HA.clear_notification(f"print_warden_validate_{pid}")
        elif verb == "RESTART":
            await restart_firmware(job_id, via)
        elif verb in ("CANCEL", "PAUSE", "RESUME"):
            res = await print_control(job_id, verb.lower(), via)
            if not res["done"]:
                if HA:
                    await HA.alert(
                        JOBS.get(job_id)["printer"],
                        "warning",
                        f"{verb.lower()} refused",
                        res["why"],
                    )
                return f"{verb.lower()} refused: {res['why']}"
    except (KeyError, ValueError, httpx.HTTPError) as e:
        log.warning("HA action %s: %s", action, e)
        why = str(e).strip("'") or type(e).__name__
        if HA and via != "the web inbox":  # the inbox shows the reason on its page
            await HA.alert("warden", "info", "tap not applied", why)
        return why
    return None


_LABELS = {
    "START": "Start",
    "REOFFER": "Offer again",
    "SKIP": "Skip",
    "BEDCLEAR": "Bed cleared",
    "FIRSTLAYER": "Looks good",
    "REPRINT": "Reprint",
    "MAINT": "Done",
    "DRIED": "Dried",
    "WEIGH": "Weighed",
    "WEIGHTOK": "As labelled",
    "CANCEL": "Cancel",
    "PAUSE": "Pause",
    "RESUME": "Resume",
    "RESTART": "Restart firmware",
}


def _label(verb: str, arg: str) -> str:
    """A tap's name for Recent when its prompt was not recorded (sent before the inbox, or never shown)."""
    if verb in ("OUTCOME", "CALIB", "VALIDATE"):
        return arg.partition(":")[2].replace("_", " ").capitalize() or verb.title()
    return _LABELS.get(verb, verb.title())


def _undo_why(e: dict[str, Any]) -> str | None:
    """Why an answer can no longer be undone, or None when it can. Only Skip, an outcome label and Bed cleared have
    an undo; Start, Cancel, Pause and Resume acted on the printer."""
    if e.get("undone_at"):
        return "already undone"
    if e.get("refused"):
        return ""
    verb, arg = e.get("verb"), str(e.get("arg") or "")
    try:
        if verb == "SKIP":
            return (
                None if JOBS.get(arg)["state"] == "skipped" else "the job has moved on"
            )
        if verb in ("OUTCOME", "LABEL"):
            jid, choice = outcome.parse(arg) if verb == "OUTCOME" else (arg, "label")
            if choice in ("failed", "more"):
                return ""
            job = JOBS.get(jid)
            same = (
                job.get("outcome")
                and abs(float(job.get("outcome_at") or 0) - e["at"]) < 30
            )
            return None if same else "labelled again since"
        if verb == "BEDCLEAR":
            if arg not in WATCHERS or BED.state(arg)["state"] != "clear":
                return "the bed is no longer marked clear"
            started = [
                j for j in JOBS.list(arg, 20) if (j.get("started_at") or 0) > e["at"]
            ]
            return "a print has started since" if started else None
    except (KeyError, ValueError):
        return "the job is gone"
    return (
        "can't be undone"
        if verb in ("START", "CANCEL", "PAUSE", "RESUME", "RESTART")
        else ""
    )


async def _undo(e: dict[str, Any], via: str) -> None:
    verb, arg = e["verb"], str(e["arg"])
    if verb == "SKIP":
        job = JOBS.transition(arg, "staged", f"undo: Skip reversed ({via})")
        if job["offer"]:
            await advance_queue(job["printer"])
        else:
            await request_start(arg)
    elif verb in ("OUTCOME", "LABEL"):
        jid = outcome.parse(arg)[0] if verb == "OUTCOME" else arg
        job = JOBS.note(
            jid,
            f"undo: label cleared ({via})",
            outcome=None,
            outcome_reason=None,
            outcome_by=None,
            outcome_at=None,
        )
        if HA:
            await HA.notify_actionable(
                f"How did {job['name']} turn out?",
                f"{job['printer']}: the label was undone. The label feeds the failure stats.",
                outcome.first(jid, job["state"] == "done"),
                tag=outcome.tag(jid),
            )
    elif verb == "BEDCLEAR":
        BED.set_state(arg, "occupied", f"undo: Bed cleared reversed ({via})")
        for job in JOBS.list(arg, 20, states=("awaiting_approval",)):
            if (job.get("approval_requested_at") or 0) >= e["at"] - 1:
                JOBS.transition(
                    job["id"], "staged", f"offer withdrawn: Bed cleared undone ({via})"
                )
                inbox.clear(JOBS, f"print_warden_{job['id']}")
                if HA:
                    await HA.clear_notification(f"print_warden_{job['id']}")
        if HA:
            await HA.notify_actionable(
                f"Clear the bed on {arg}",
                "Tap when the bed is empty. Starts stay blocked until then.",
                [(f"PRINT_WARDEN_BEDCLEAR_{arg}", "Bed cleared")],
                tag=f"print_warden_bed_{arg}",
            )
    inbox.update_answer(JOBS, {**e, "undone_at": time.time()})


def _recent_answers(now: float) -> list[dict[str, Any]]:
    out = []
    for e in inbox.recent(JOBS, now):
        why = _undo_why(e)
        out.append({**e, "undo_ok": why is None, "undo_why": why})
    return out


async def _on_outcome_tap(payload: str, via: str = "phone tap") -> None:
    job_id, choice = outcome.parse(payload)
    job = JOBS.get(job_id)
    if choice in ("failed", "more") and HA:
        await HA.notify_actionable(
            f"Why did {job['name']} fail?",
            "Pick the closest; More… for the rest.",
            outcome.reasons(job_id, 1 if choice == "failed" else 2),
            tag=outcome.tag(job_id),
        )
        if choice == "more":
            return
    label_job(
        job_id,
        "good" if choice == "good" else "failed",
        None if choice in ("good", "failed") else choice,
        via,
    )
    if choice in outcome.REASONS and HA:
        await HA.notify_actionable(
            f"Reprint {job['name']}?",
            f"Labelled {choice.replace('_', ' ')}. Reprint queues the same gcode; it starts on its own tap.",
            [outcome.reprint(job_id)],
            tag=outcome.tag(job_id),
        )
    elif choice != "failed" and HA:
        await HA.clear_notification(outcome.tag(job_id))


async def _on_calibration_tap(payload: str, via: str = "phone tap") -> None:
    job_id, _, choice = payload.partition(":")
    job = JOBS.get(job_id)
    cal = job.get("calibration")
    if not cal:
        raise ValueError(f"job {job_id} is not a calibration print")
    if choice == "more":
        if HA:
            await HA.notify_actionable(
                f"Which section of the {cal['kind']} tower looked best?",
                "Sections count from the bottom.",
                calibration.choices(job_id, cal, 2),
                tag=outcome.tag(job_id),
            )
        return
    await record_calibration(job_id, int(choice), via)
    if HA:
        await HA.clear_notification(outcome.tag(job_id))


@mcp.tool()
async def record_calibration(
    job_id: str, section: int, recorded_by: str
) -> dict[str, Any]:
    """Save the best-looking section of a finished calibration tower (1 = bottom) to its spool in Spoolman; later jobs
    with that spool use it. Use the operator's words: `recorded_by` names who chose. The job is labelled good."""
    job = JOBS.get(job_id)
    cal = job.get("calibration")
    if not cal:
        raise ValueError(f"job {job_id} is not a calibration print")
    if job["state"] != "done":
        raise ValueError(
            f"job {job_id} is {job['state']}; only a finished tower is read"
        )
    if not (SPOOLMAN and cal.get("spool_id")):
        raise ValueError("the tower's spool is unknown, or Spoolman is not configured")
    current = await SPOOLMAN.spool(int(cal["spool_id"]))
    field, value = calibration.result(cal, section, current.get("tuning") or {})
    spool = await SPOOLMAN.set_tuning(int(cal["spool_id"]), field, value)
    label_job(job_id, "good", None, recorded_by)
    JOBS.note(
        job_id,
        f"section {section} chosen: {field} = {value} on spool {cal['spool_id']}",
    )
    return {
        "spool_id": cal["spool_id"],
        "field": field,
        "value": value,
        "tuning": spool.get("tuning"),
    }


@mcp.tool()
async def calibrate(
    printer: str, kind: str, quality: str = "standard", bowden: bool = False
) -> dict[str, Any]:
    """Slice a calibration tower for the spool loaded on `printer` (set_active_spool first) and queue it like any job:
    it starts only on a tap or auto_start. `kind`: "temp" (nozzle temperature, 10 °C either side of the spool's),
    "flow" (extrusion multiplier 96-104 %) or "pa" (pressure advance; `bowden` for a Bowden extruder's range). Five
    sections; after the print the phone asks which looked best and saves it to the spool (record_calibration from
    chat). The printer's flow and pressure advance are put back at the end of the tower."""
    w = _w(printer)
    sid = JOBS.kv_get(f"active_spool:{printer}")
    if not (SPOOLMAN and sid):
        raise ValueError(
            f"no active spool on {printer}: set_active_spool first (needs Spoolman)"
        )
    spool = await SPOOLMAN.spool(int(sid))
    mat = spool["material"]
    if mat not in w.p.filaments:
        raise ValueError(f"{printer} has no {mat} filament profile")
    base = (spool.get("tuning") or {}).get("nozzle_temp") or spool.get("extruder_temp")
    if not base and kind == "temp":
        fil = slicer.flatten(
            slicer.search_dirs(CFG.slicer), "filament", w.p.filaments[mat]
        )
        base = float((fil.get("nozzle_temperature") or ["0"])[0]) or None
    vals = calibration.values(kind, base, bowden)
    reset = calibration.restore(
        kind, (w.mr.state.get("extruder") or {}).get("pressure_advance")
    )
    UPLOADS.mkdir(parents=True, exist_ok=True)
    model = f"calibration_tower_{kind}.stl"
    (UPLOADS / model).write_bytes(calibration.tower_stl())
    res = await _submit_job(
        printer,
        model,
        mat,
        quality,
        name=f"{kind}_tower_spool{sid}",
        calibration=calibration.spec(kind, vals, int(sid), reset),
    )
    if kind == "pa" and reset is None:
        res["warnings"] = [
            *res.get("warnings", []),
            (
                "the printer's pressure advance was unknown, so the tower's last value stays set until Klipper "
                "restarts or a job sets it"
            ),
        ]
    res["sections"] = [calibration.label(kind, v) for v in vals]
    return res


@mcp.tool()
async def fault_test(printer: str, requested_by: str) -> dict[str, Any]:
    """Stage the live test of error handling: a 20 mm cube whose gcode stops itself at the start of layer 2 with a
    move far past the X limit, which Klipper refuses ("Move out of range") before anything moves. It is queued and
    offered like any job and starts only on a tap or chat consent. Then the stop is diagnosed, the phone offers
    Reprint, and an idle printer still heating is switched off. The job stays out of failure stats, "failed before"
    and repeat-cause warnings. `requested_by` is recorded on the job (e.g. "validate row 39")."""
    if not requested_by.strip():
        raise ValueError("requested_by: say who asked for the fault test")
    w = _w(printer)
    mat = await _loaded(printer) or min(w.p.filaments, default=None)
    if not mat or mat not in w.p.filaments:
        raise ValueError(f"{printer} has no filament profile for {mat}")
    quality = "draft" if "draft" in w.p.processes else min(w.p.processes)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    model = "fault_test_cube.stl"
    (UPLOADS / model).write_bytes(calibration.tower_stl(1, 10.0))
    res = await _submit_job(
        printer,
        model,
        mat,
        quality,
        name="fault_test",
        calibration=calibration.fault_spec(),
    )
    JOBS.note(res["id"], f"fault test requested by {requested_by.strip()}")
    return res


@mcp.tool()
async def ask_operator(
    title: str, message: str, choices: list[str], note_choice: str | None = None
) -> dict[str, Any]:
    """Ask the operator a question on the phone, as buttons (`choices`, up to three). The choice named in
    `note_choice` asks for a typed reply too. A tap only records the answer, which `operator_answer` reads; nothing
    else happens. The live-validation session (`print-warden validate session`) asks each row's step this way."""
    if not 1 <= len(choices) <= 3:
        raise ValueError("choices: one to three buttons")
    pid = uuid.uuid4().hex[:10]
    JOBS.kv_set(
        f"operator_prompt:{pid}", json.dumps({"choices": choices, "at": time.time()})
    )
    actions: list[tuple[str, ...]] = [
        (f"PRINT_WARDEN_VALIDATE_{pid}:{i}", c, "textInput")
        if c == note_choice
        else (f"PRINT_WARDEN_VALIDATE_{pid}:{i}", c)
        for i, c in enumerate(choices)
    ]
    sent = bool(
        HA
        and await HA.notify_actionable(
            title, message, actions, tag=f"print_warden_validate_{pid}"
        )
    )
    return {"prompt_id": pid, "sent": sent}


@mcp.tool()
def operator_answer(prompt_id: str) -> dict[str, Any]:
    """The operator's tap on an `ask_operator` prompt: {answered, choice, note}."""
    raw = JOBS.kv_get(f"operator_answer:{prompt_id}")
    if not raw:
        return {"answered": False, "choice": None, "note": None}
    return {"answered": True, **json.loads(raw)}


def _spoolman() -> Spoolman:
    if not SPOOLMAN:
        raise ValueError("Spoolman is not configured")
    return SPOOLMAN


def _weighed_at(ids: list[int]) -> dict[int, float]:
    out = {}
    for sid in ids:
        if raw := JOBS.kv_get(f"weighed:{sid}"):
            out[sid] = float(json.loads(raw)["t"])
    return out


def _opened_at(spool: dict[str, Any]) -> float | None:
    """When a spool was opened, or last dried: what drying and weigh-in reminders count from."""
    dried = JOBS.kv_get(f"dried:{spool['id']}")
    return max(
        filter(
            None, (upkeep._ts(spool.get("first_used")), float(dried) if dried else None)
        ),
        default=None,
    )


def _printer_of(spool_id: int) -> str | None:
    return next(
        (n for n in WATCHERS if JOBS.kv_get(f"active_spool:{n}") == str(spool_id)), None
    )


@mcp.tool()
async def register_spool(
    vendor: str,
    material: str,
    color: str,
    registered_by: str,
    net_weight_g: float = 1000,
    spool_weight_g: float | None = None,
    price: float | None = None,
    location: str | None = None,
    name: str | None = None,
    diameter_mm: float = 1.75,
    density: float | None = None,
) -> dict[str, Any]:
    """Register a new spool from the box in Spoolman: vendor and filament matched (case-insensitive, by material and
    colour) or created, then the spool. `color` is #RRGGBB or a common name; `spool_weight_g` is the empty spool
    (weigh one, or the vendor's figure) and is what weigh-ins subtract. Returns the spool and its label code (S<id>)."""
    sm = _spoolman()
    mat = material.upper()
    hex_, cname = spools.color(color)
    vid = await sm.vendor_id(vendor.strip())
    fields = {
        "name": name or f"{mat} {cname}",
        "material": mat,
        "color_hex": hex_,
        "density": density or spools.DENSITY.get(mat, 1.24),
        "diameter": diameter_mm,
        "weight": net_weight_g,
        "spool_weight": spool_weight_g,
    }
    fid, created = await sm.filament_id(
        vid, {k: v for k, v in fields.items() if v is not None}
    )
    spool = await sm.create_spool(
        {
            k: v
            for k, v in {
                "filament_id": fid,
                "initial_weight": net_weight_g,
                "spool_weight": spool_weight_g,
                "price": price,
                "location": location,
                "comment": f"registered by {registered_by} via print-warden",
            }.items()
            if v is not None
        }
    )
    return {
        "spool": spool,
        "code": spools.code(spool["id"]),
        "filament_created": created,
    }


@mcp.tool()
async def weigh_spool(
    spool: str, gross_g: float, weighed_by: str, empty_g: float | None = None
) -> dict[str, Any]:
    """Record a scale reading for a spool (code S12 or id): remaining = gross − the empty spool's weight, written to
    Spoolman. Also compares what the warden counted as used since the last weigh-in with what the scale says, and
    flags a drift over 5 % (wrong density or diameter, or loads and purges done by hand). `empty_g` sets the empty
    spool's weight when Spoolman has none; without it, a new spool's is worked out from its net weight, and a reading
    too light for that is refused as a short spool."""
    sid = spools.parse_code(spool)
    if printer := _printer_of(
        sid
    ):  # weighed mid-print: what the print used is in the reading already
        await WATCHERS[printer].take_so_far(sid)
    return await _weigh(spool, gross_g, weighed_by, empty_g)


async def _weigh(
    spool: str, gross_g: float, weighed_by: str, empty_g: float | None = None
) -> dict[str, Any]:
    sm = _spoolman()
    sid = spools.parse_code(spool)
    raw = await sm.raw_spool(sid)
    empty = empty_g or spools.empty_weight(raw)
    last = JOBS.kv_get(f"weighed:{sid}")
    new = not last and spools.unused(raw)
    if not empty and new:
        empty = empty_g = spools.implied_empty(
            spools.code(sid), float(gross_g), float(raw["remaining_weight"])
        )
    if not empty:
        raise ValueError(
            f"Spoolman has no empty-spool weight for {spools.code(sid)}: weigh an empty spool of this kind and pass empty_g"
        )
    measured = max(0.0, float(gross_g) - empty)
    counted = float(raw.get("remaining_weight") or 0)
    reference = (
        float(json.loads(last)["g"])
        if last
        else float(
            raw.get("initial_weight")
            or (raw.get("filament") or {}).get("weight")
            or counted
        )
    )
    d = spools.drift(reference, counted, measured)
    if new:  # nothing counted yet: a difference is the spool's, not the counting's
        d.update(drift_pct=None, flag=spools.short_flag(reference, measured))
    fields: dict[str, Any] = {"remaining_weight": measured}
    if empty_g:
        fields["spool_weight"] = empty_g
    summary = await sm.update_spool(sid, fields)
    JOBS.kv_set(
        f"weighed:{sid}",
        json.dumps({"t": time.time(), "g": measured, "by": weighed_by}),
    )
    JOBS.kv_set(f"upkeep_alerted:weigh:{sid}", "0")
    if HA:
        await HA.clear_notification(_upkeep_tag(f"weigh:{sid}"))
    STORE.add(
        Event(
            _printer_of(sid) or "warden",
            "spool_weighed",
            "warning" if d["flag"] else "info",
            f"{spools.code(sid)} weighed {measured:.0f} g left (counted {counted:.0f} g; {weighed_by})"
            + (f": {d['flag']}" if d["flag"] else ""),
            {"spool_id": sid, **d},
            alert=False,
        )
    )
    return {
        "code": spools.code(sid),
        "printer": _printer_of(sid),
        "remaining_g": measured,
        "counted_g": counted,
        **d,
        "spool": summary,
    }


async def _weight_prompt(printer: str, sid: int) -> str | None:
    """A new spool going on with a net weight nobody has checked: ask for a scale reading, or the operator's word
    that it is full. Returns the warning, or None when it was weighed, confirmed or already printed from."""
    if JOBS.kv_get(f"weighed:{sid}") or JOBS.kv_get(f"weight_ok:{sid}"):
        return None
    raw = await _spoolman().raw_spool(sid)
    if not spools.unused(raw):
        return None
    code, net = spools.code(sid), float(raw["remaining_weight"])
    if HA:
        await HA.notify_actionable(
            f"Weigh {code} before its first print",
            f"It is entered as {net:.0f} g, which nobody has checked. Reply with what the scale reads, spool "
            "included (grams), or confirm it is full.",
            [
                (f"PRINT_WARDEN_WEIGH_{sid}", "Enter grams", "textInput"),
                (f"PRINT_WARDEN_WEIGHTOK_{sid}", "Full, as labelled"),
            ],
            tag=_upkeep_tag(f"weigh:{sid}"),
        )
    return f"{code}'s {net:.0f} g is as entered, not weighed: weigh it (weigh_spool) so the count starts right"


@mcp.tool()
async def swap_spool(
    printer: str, spool: str, swapped_by: str, outgoing_gross_g: float | None = None
) -> dict[str, Any]:
    """Put a spool (code S12 or id) on a printer: the outgoing spool is weighed first when `outgoing_gross_g` is
    given, the new one becomes active, and the result says whether it suits the printer's queue (material, grams)
    and whether it is due for drying. A spool whose weight was never checked gets a warning and a phone prompt for a
    scale reading. During a print, what it used up to its last pause comes off the outgoing spool and the rest will
    come off this one (`charged_to_previous`). The queue is then offered again."""
    sm = _spoolman()
    w = _w(printer)
    sid = spools.parse_code(spool)
    out: dict[str, Any] = {"printer": w.p.name}
    old = JOBS.kv_get(f"active_spool:{printer}")
    new = await sm.spool(sid)
    out["charged_to_previous"] = await w.change_spool(sid)
    if old and outgoing_gross_g is not None:
        out["outgoing"] = await _weigh(old, outgoing_gross_g, swapped_by)
        if int(old) == sid:
            new = out["outgoing"]["spool"]
    _set_loaded(printer, new)
    opened = _opened_at(new)
    out["active_spool"] = new
    out["warnings"] = spools.swap_checks(
        new,
        JOBS.queue(printer),
        (time.time() - opened) / 86400 if opened else None,
        CFG.upkeep.dry_after_days.get(new["material"]),
    )
    if ask := await _weight_prompt(printer, sid):
        out["warnings"].append(ask)
    JOBS.kv_set(
        f"swapped:{printer}",
        json.dumps({"t": time.time(), "from": old, "to": sid, "by": swapped_by}),
    )
    STORE.add(
        Event(
            printer,
            "spool_swapped",
            "info",
            f"{spools.code(sid)} loaded ({new['name'] or new['material']}; {swapped_by})",
            {"spool_id": sid, "previous": old},
            alert=False,
        )
    )
    await sm.update_spool(sid, {"location": printer})
    out["queue"] = await advance_queue(printer)
    return out


@mcp.tool()
async def price_spool(spool: str, price: float, priced_by: str) -> dict[str, Any]:
    """Set what a spool cost, so prints on it get a filament cost (grams × price over the spool's net weight). The
    cost is set from the next print on; finished prints keep theirs."""
    if price <= 0:
        raise ValueError("price must be above 0")
    sm = _spoolman()
    sid = spools.parse_code(spool)
    fields: dict[str, Any] = {"price": price}
    raw = await sm.raw_spool(sid)
    if not raw.get("initial_weight"):
        net = (raw.get("filament") or {}).get("weight")
        if not net:
            raise ValueError(
                f"{spools.code(sid)} has no net weight in Spoolman to spread the price over"
            )
        fields["initial_weight"] = net
    summary = await sm.update_spool(sid, fields)
    STORE.add(
        Event(
            _printer_of(sid) or "warden",
            "spool_priced",
            "info",
            f"{spools.code(sid)} priced {price:.2f} ({priced_by})",
            alert=False,
        )
    )
    return {"code": spools.code(sid), "price": price, "spool": summary}


@mcp.tool()
async def move_spool_use(
    from_spool: str, to_spool: str, grams: float, moved_by: str
) -> dict[str, Any]:
    """Correct the books when a print came off the wrong spool: `from_spool` gets `grams` back and `to_spool` loses
    them. Works on a retired spool too. Refused when it would leave a spool over its net weight or below zero."""
    sm = _spoolman()
    a, b = spools.parse_code(from_spool), spools.parse_code(to_spool)
    if a == b:
        raise ValueError("give two different spools")
    source, target = await sm.raw_spool(a), await sm.raw_spool(b)
    left_a, left_b = spools.moved(source, target, grams)
    one = await sm.update_spool(a, {"remaining_weight": left_a})
    try:
        two = await sm.update_spool(b, {"remaining_weight": left_b})
    except httpx.HTTPError:
        await sm.update_spool(a, {"remaining_weight": source["remaining_weight"]})
        raise
    STORE.add(
        Event(
            _printer_of(b) or "warden",
            "spool_use_moved",
            "info",
            f"{grams:g} g of use moved from {spools.code(a)} ({left_a:.0f} g left) to {spools.code(b)} "
            f"({left_b:.0f} g left; {moved_by})",
            {"from": a, "to": b, "grams": grams},
            alert=False,
        )
    )
    return {"grams": grams, "from": one, "to": two}


@mcp.tool()
async def retire_spool(spool: str, retired_by: str) -> dict[str, Any]:
    """Archive an empty spool in Spoolman (it leaves stock and reorder counts) and unload it from any printer.
    `flag` says so when it still had 50 g or more counted, since its start weight or the counting was then wrong."""
    sm = _spoolman()
    sid = spools.parse_code(spool)
    if printer := _printer_of(sid):
        await WATCHERS[printer].take_so_far(sid, at_pause=True)
    summary = await sm.update_spool(sid, {"archived": True})
    counted = summary.get("remaining_g")
    flag = spools.leftover_flag(spools.code(sid), counted)
    if printer:
        JOBS.kv_delete(f"active_spool:{printer}")
    STORE.add(
        Event(
            printer or "warden",
            "spool_retired",
            "warning" if flag else "info",
            f"{spools.code(sid)} retired ({retired_by})"
            + (f": {flag}" if flag else ""),
            {"spool_id": sid, "counted_left_g": counted},
            alert=False,
        )
    )
    return {
        "code": spools.code(sid),
        "unloaded_from": printer,
        "counted_left_g": counted,
        "flag": flag,
        "spool": summary,
    }


REPRINT_FIELDS = (
    "printer", "name", "material", "quality", "stl", "gcode", "preview", "est_seconds", "filament_g",
    "filament_m", "layers", "max_z", "warnings", "slice_blockers", "copies", "model_hash", "overrides",
    "orient", "calibration", "source_url", "source_title", "author", "license",
)  # fmt: skip


@mcp.tool()
async def reprint(job_id: str, requested_by: str, offer: bool = True) -> dict[str, Any]:
    """Queue a finished or failed job again on the same printer: its own sliced gcode, uploaded afresh, with the same
    settings. Nothing starts: it is offered like any job (phone tap or auto_start) and the start checks apply,
    loaded material included. `requested_by` names who asked. Returns the new job and what the queue did."""
    old = JOBS.get(job_id)
    if old["state"] not in ("done", "failed"):
        raise ValueError(
            f"job {old['name']} is {old['state']}; only a finished job can be reprinted"
        )
    gcode = Path(old["gcode"] or "")
    if not gcode.is_file():
        raise ValueError(
            f"the sliced gcode of {old['name']} is gone; submit the model again"
        )
    w = _w(old["printer"])
    job = JOBS.create(
        **{k: old.get(k) for k in REPRINT_FIELDS}, offer=offer, reprint_of=job_id
    )
    JOBS.note(job["id"], f"reprint of {job_id} ({requested_by})")
    remote = f"warden/{job['id']}_{old['name']}_{old['material']}.gcode"
    try:
        await moonraker.upload_gcode(w.p.moonraker, gcode, remote)
    except httpx.HTTPError as e:
        JOBS.transition(job["id"], "failed", f"upload failed: {e}", error=str(e))
        raise
    job = JOBS.transition(
        job["id"],
        "staged",
        f"uploaded to {old['printer']} as {remote}",
        remote_name=remote,
    )
    STORE.add(
        Event(
            old["printer"],
            "job_staged",
            "info",
            f"Reprint of {old['name']} staged ({requested_by})",
            {"job_id": job["id"], "reprint_of": job_id},
            alert=False,
        )
    )
    result = {**_job_public(job)}
    if offer:
        result["queue"] = await advance_queue(old["printer"])
    return result


def label_job(job_id: str, result: str, reason: str | None, who: str) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job["state"] not in ("done", "failed"):
        raise ValueError(
            f"job {job_id} is {job['state']}; only finished prints are labelled"
        )
    fields = outcome.label(result, reason)
    note = f"labelled {result}" + (f" ({reason})" if reason else "") + f" by {who}"
    return JOBS.note(job_id, note, outcome_by=who, outcome_at=time.time(), **fields)


@mcp.tool()
def label_print(
    job_id: str, result: str, labelled_by: str, reason: str | None = None
) -> dict[str, Any]:
    """Record how a finished print really turned out: result 'good', or 'failed' with a reason (adhesion, spaghetti,
    layer_shift, under_extrusion, other). Use the operator's words: `labelled_by` names who said so. A label changes
    nothing on the printer; it feeds printer_stats and the "failed before" warning on submit_job, and a later label
    replaces an earlier one."""
    job = label_job(job_id, result, reason, labelled_by)
    choice = (
        "Good"
        if result == "good"
        else "Failed" + (f": {reason.replace('_', ' ')}" if reason else "")
    )
    _chat_answer(
        "LABEL", job_id, choice, f"{job['name']} on {job['printer']}", labelled_by
    )
    return {k: job[k] for k in ("id", "name", "state", "outcome", "outcome_reason")}


async def restart_firmware(printer: str, who: str) -> None:
    """FIRMWARE_RESTART for an operator's tap on a shutdown alert: only while Klipper is shut down (or in an error
    that asks for the restart, `rules.restart_helps`) and no print is running, so a stale button cannot restart a
    printer that has moved on. One tap is one restart; `_restart_followup` says whether Klipper came back."""
    w = _w(printer)
    state, message = await moonraker.klippy_info(w.p.moonraker)
    if not rules.restart_helps(state, message):
        raise ValueError(
            f"Klipper on {printer} is {state}, not shut down: nothing to restart"
        )
    active = JOBS.find_active(printer)
    if active and active["state"] == "printing":
        raise ValueError(f"{active['name']} is printing on {printer}")
    await moonraker.firmware_restart(w.p.moonraker)
    STORE.add(
        Event(
            printer,
            "firmware_restart",
            "info",
            f"FIRMWARE_RESTART ({who})",
            {"by": who},
            alert=False,
        )
    )
    if HA:
        await HA.clear_notification(restart_tag(printer))
    task = asyncio.get_running_loop().create_task(_restart_followup(printer))
    _RESTARTS.add(task)
    task.add_done_callback(_RESTARTS.discard)


_RESTARTS: set[asyncio.Task[None]] = set()
RESTART_WAIT_S = 60.0
RESTART_POLL_S = 4.0


async def _restart_followup(printer: str) -> None:
    """After a tapped restart: tell the operator that Klipper is ready, or why it is not, with the button again when
    another restart may help. Never restarts by itself."""
    w = _w(printer)
    state, message, before = "unknown", "", None
    deadline = time.monotonic() + RESTART_WAIT_S
    while time.monotonic() < deadline:
        await asyncio.sleep(RESTART_POLL_S)
        try:
            state, message = await moonraker.klippy_info(w.p.moonraker)
        except (httpx.HTTPError, ValueError) as e:
            state, message = "unreachable", str(e)
        # a state read just after the restart can be the old one: it has to hold for two reads
        if state == "ready" or (state in ("shutdown", "error") and state == before):
            break
        before = state
    if state == "ready":
        if HA:
            await HA.alert(
                printer, "info", f"{printer}: Klipper is ready", "The restart worked."
            )
        return
    if await w.read_mains() == "off":
        if HA:
            await HA.alert(
                printer,
                "info",
                f"{printer} is powered off",
                "Klipper stays down until the printer has power. The next print powers it on and restarts Klipper.",
            )
        return
    again = rules.restart_helps(state, message)
    why = " ".join(message.split())[:200] or f"Klipper is {state}."
    if state == "error" and again:
        why = (
            "The board was still shut down. After it loses power or its USB link, the first restart often only "
            f"reconnects it and a second one resets it. {why}"
        )
    STORE.add(
        Event(
            printer,
            "firmware_restart_failed",
            "warning",
            f"Klipper did not come back after the restart ({state}): {why}",
            {"klippy": state, "state_message": message[:500]},
        )
    )
    if not HA:
        return
    title = f"{printer}: the restart did not bring Klipper back"
    if again:
        await HA.notify_actionable(
            title,
            why,
            [(f"PRINT_WARDEN_RESTART_{printer}", "Restart firmware")],
            tag=restart_tag(printer),
        )
    else:
        await HA.alert(printer, "warning", title, why)


async def print_control(job_id: str, action: str, who: str) -> dict[str, Any]:
    """Cancel, pause or resume a running print for an operator's tap. The button names a job; the job must still be the one
    printing (same file on the printer), so a stale button from an earlier print cannot touch the current one."""
    job = JOBS.get(job_id)
    w = _w(job["printer"])
    st = w.status()
    why = None
    if job["state"] != "printing":
        why = f"job {job['name']} is {job['state']}, not printing"
    elif (st.get("filename") or "") != job["remote_name"]:
        why = f"the printer is running {st.get('filename') or 'nothing'}, not {job['name']}"
    elif action == "cancel" and st.get("state") not in ("printing", "paused"):
        why = f"printer is {st.get('state')}"
    elif action == "pause" and st.get("state") != "printing":
        why = f"printer is {st.get('state')}, not printing"
    elif action == "resume" and st.get("state") != "paused":
        why = f"printer is {st.get('state')}, not paused"
    if why:
        JOBS.note(job_id, f"{action} refused ({who}): {why}")
        return {"done": False, "why": why}
    if action == "cancel":
        await moonraker.cancel_print(w.p.moonraker)
    elif action == "pause":
        await moonraker.pause_print(w.p.moonraker)
    else:
        await moonraker.resume_print(w.p.moonraker)
    JOBS.note(job_id, f"{action} sent ({who})")
    STORE.add(
        Event(
            job["printer"],
            f"print_{action}_requested",
            "warning",
            f"{action.capitalize()} {job['name']} ({who})",
            {"job_id": job_id},
        )
    )
    if HA:
        for tag in ("fl", "pause", "spool"):
            await HA.clear_notification(f"print_warden_{tag}_{job_id}")
    if action == "pause":
        await w.paused_by_tap(job, who)
    return {"done": True, "why": None}


def _model_name(name: str) -> str:
    base = Path(name.split("?")[0]).name
    if Path(base).suffix.lower() not in MODEL_SUFFIXES:
        raise ValueError(f"{name!r}: models must be {' or '.join(MODEL_SUFFIXES)}")
    return base


async def _download(url: str, name: str, headers: dict[str, str] | None = None) -> Path:
    buf = bytearray()
    async with (
        httpx.AsyncClient(timeout=60, follow_redirects=True) as c,
        c.stream("GET", url, headers=headers) as r,
    ):
        r.raise_for_status()
        async for chunk in r.aiter_bytes():
            buf += chunk
            if len(buf) > MAX_MODEL_BYTES:
                raise ValueError(f"{url} exceeds {MAX_MODEL_BYTES >> 20} MB")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    dst = UPLOADS / name
    dst.write_bytes(bytes(buf))
    return dst


async def _model_page(url: str) -> intake.Page:
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        return await intake.resolve(url, c, CFG.thingiverse_token)


async def _resolve_model(
    model: str, file: str | None = None
) -> tuple[Path, intake.Page | None]:
    """The model on disk, and the page it came from when `model` was a model page URL."""
    if model.startswith(("http://", "https://")):
        if intake.is_model_file(model):
            return await _download(model, _model_name(httpx.URL(model).path)), None
        page = await _model_page(model)
        f = page.pick(file)
        return await _download(f.url, _model_name(f.name), f.headers), page
    p = UPLOADS / _model_name(model)
    if not p.exists():
        raise FileNotFoundError(
            f"{model} not found; send it with send_model or POST it to {CFG.public_url}/upload first"
        )
    return p, None


async def upload(request: Request) -> JSONResponse:
    length = request.headers.get("content-length") or "0"
    if not length.isdigit() or int(length) > MAX_MODEL_BYTES + 65536:
        return JSONResponse({"error": "file too large"}, status_code=413)
    form = await request.form()
    f = form.get("file")
    if not isinstance(f, UploadFile) or not f.filename:
        return JSONResponse(
            {"error": "multipart field 'file' required"}, status_code=400
        )
    try:
        name = _model_name(f.filename)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    data = await f.read()
    if len(data) > MAX_MODEL_BYTES:
        return JSONResponse({"error": "file too large"}, status_code=413)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    (UPLOADS / name).write_bytes(data)
    return JSONResponse({"ok": True, "model": name})


async def upload_link(request: Request) -> JSONResponse:
    """PUT one file to a link from request_upload. The link is taken while the upload runs, so two cannot race, and
    put back when the file did not arrive whole or was refused."""
    key = request.path_params["key"]
    link = UPLOAD_LINKS.pop(key, None)
    if link is None or link.expires < time.time():
        return JSONResponse(
            {"error": "this upload link is unknown, used or expired"}, status_code=404
        )
    stored = False
    try:
        if request.headers.get("content-type", "").startswith("multipart/"):
            return JSONResponse(
                {"error": "send the file itself as the body (curl -T), not a form"},
                status_code=415,
            )
        length = request.headers.get("content-length") or "0"
        too_large = not length.isdigit() or int(length) > MAX_MODEL_BYTES
        buf = bytearray()
        if not too_large:
            async for chunk in request.stream():
                buf += chunk
                if too_large := len(buf) > MAX_MODEL_BYTES:
                    break
        if too_large:
            return JSONResponse({"error": "file too large"}, status_code=413)
        try:
            facts = await asyncio.to_thread(
                _store_model, link.name, bytes(buf), link.sha256
            )
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        stored = True
        log.info("%s uploaded through a one-time link", link.name)
        return JSONResponse({"ok": True, **facts})
    finally:
        if not stored:
            UPLOAD_LINKS[key] = link


def _secret_ok(request: Request, secret: str | None) -> bool:
    """Fail closed: an unset secret disables the route."""
    given = request.query_params.get("secret") or ""
    return bool(secret) and hmac.compare_digest(given.encode(), (secret or "").encode())


async def ha_action(request: Request) -> JSONResponse:
    if not _secret_ok(request, CFG.ha.action_secret if CFG.ha else None):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    payload = await request.json()
    await _on_ha_action(str(payload.get("action", "")), payload)
    return JSONResponse({"ok": True})


async def obico_webhook(request: Request) -> JSONResponse:
    if not _secret_ok(request, CFG.obico_webhook_secret):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    payload = await request.json()
    name = (payload.get("printer") or {}).get("name") or ""
    w = next((w for n, w in WATCHERS.items() if n.lower() == name.lower()), None)
    kind, sev, msg, img = obico_event_to_alert(payload)
    ev = Event(
        w.p.name if w else name or "unknown",
        kind,
        sev,
        msg,
        {"obico": payload, "img_url": img},
        alert=sev != "info",
    )
    if w:
        await w.handle(ev)
    else:
        STORE.add(ev)
    return JSONResponse({"ok": True})


HEALTH_API = 1


def _last_shutdown(printer: str, now: float) -> dict[str, Any] | None:
    """The classified cause of a Klipper shutdown in the last week that Klipper has not been ready since."""
    for ev in STORE.query(printer, since=now - 7 * 86400, limit=200):
        if ev["kind"] == "klippy_ready":
            return None
        if ev["kind"] == "klippy_shutdown":
            data = ev.get("data") or {}
            cause = data.get("cause") or "unknown"
            expected = data.get("mains") == "off"
            return {
                "cause": cause,
                "hint": rules.MAINS_OFF_HINT
                if expected
                else rules.SHUTDOWN_HINTS.get(cause, rules.UNKNOWN_HINT),
                "s_ago": round(now - ev["ts"]),
                "expected": expected,
            }
    return None


def _outcomes_7d(printer: str, now: float) -> dict[str, int]:
    finished = [
        j
        for j in JOBS.since(now - 7 * 86400, printer)
        if j["state"] in ("done", "failed") and not calibration.is_test(j)
    ]
    return {
        "prints": len(finished),
        "failed": sum(1 for j in finished if outcome.failed(j)),
    }


def health_report() -> dict[str, Any]:
    """The unauthenticated status contract (api 1) read by monitors such as homelab-helper. Fields are only added
    within an api version; no file names, job names or URLs. Added after 0.3.0: `last_shutdown` (classified cause of
    a shutdown Klipper has not recovered from; `expected` when it happened with mains off), `outcomes_7d`,
    `maintenance_due` and `health` (the kinds of printer-health finding from the last hourly check)."""
    now = time.time()
    printers = {}
    for n, w in WATCHERS.items():
        st = w.status()
        left = _print_left_s(n)
        printers[n] = {
            "connected": bool(st.get("moonraker_connected")),
            "klippy": st.get("klippy"),
            "state": st.get("state"),
            "progress_pct": st.get("progress_pct")
            if st.get("state") in ("printing", "paused")
            else None,
            "finishes_in_s": round(left) if left is not None else None,
            "bed": BED.state(n)["state"],
            "queue": len(JOBS.queue(n)),
            "last_update_s_ago": st.get("last_update_s_ago"),
            "last_shutdown": _last_shutdown(n, now),
            "outcomes_7d": _outcomes_7d(n, now),
            "maintenance_due": [m["item"] for m in _maintenance(n, now) if m["due"]],
            "health": sorted(
                {
                    f["kind"]
                    for f in json.loads(JOBS.kv_get(f"health_findings:{n}") or "[]")
                }
            ),
        }
    return {
        "ok": all(p["connected"] for p in printers.values()),
        "api": HEALTH_API,
        "version": __version__,
        "printers": printers,
    }


async def health(_: Request) -> JSONResponse:
    return JSONResponse(health_report())


_SERVICES: dict[str, Any] = {"at": 0.0, "data": None}
SERVICES_CACHE_S = 60


async def _services() -> dict[str, Any]:
    """What the Health page says about the warden's own connections, checked at most every minute."""
    if _SERVICES["data"] and time.time() - _SERVICES["at"] < SERVICES_CACHE_S:
        return dict(_SERVICES["data"])
    checks: dict[str, tuple[bool | None, str]] = {}
    unpriced: list[str] = []
    if HA:
        try:
            r = await HA._c.get("/api/", timeout=3)
            checks["Home Assistant"] = (
                r.status_code == 200,
                f"HTTP {r.status_code}" if r.status_code != 200 else "reachable",
            )
        except httpx.HTTPError as e:
            checks["Home Assistant"] = (False, str(e) or type(e).__name__)
    else:
        checks["Home Assistant"] = (None, "not configured")
    if CFG.spoolman_url:
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                r = await c.get(f"{CFG.spoolman_url}/api/v1/health")
            checks["Spoolman"] = (
                r.status_code == 200,
                "reachable" if r.status_code == 200 else f"HTTP {r.status_code}",
            )
            if r.status_code == 200:
                unpriced = spools.unpriced(await _spoolman().spools())
        except httpx.HTTPError as e:
            checks["Spoolman"] = (False, str(e) or type(e).__name__)
    else:
        checks["Spoolman"] = (None, "not configured")
    checks["Obico webhook"] = (
        (True, "secret set")
        if CFG.obico_webhook_secret
        else (None, "off (OBICO_WEBHOOK_SECRET unset)")
    )
    checks["Browser sign-in"] = (
        (True, "on")
        if CFG.operator_password
        else (None, "off (PRINT_WARDEN_OPERATOR_PASSWORD unset)")
    )
    try:
        free = shutil.disk_usage(CFG.storage_dir).free / 1e9
    except OSError:
        free = None
    skew: dict[str, float | None] = {}
    latest = None
    async with httpx.AsyncClient(timeout=5) as c:
        for n, w in WATCHERS.items():
            skew[n] = await upkeep_checks.clock_skew(w.p.moonraker, c)
        if CFG.update_check:
            latest = await upkeep_checks.latest_release(c)
        notes = (
            await upkeep_checks.upgrade_notes(c, latest, __version__)
            if latest and upkeep_checks.newer(latest, __version__)
            else []
        )
    data = {
        "checks": checks,
        "free_gb": free,
        "unpriced": unpriced,
        "version": __version__,
        "skew": skew,
        "latest": latest,
        "update": upkeep_checks.update_command(latest)
        if latest and upkeep_checks.newer(latest, __version__)
        else None,
        "upgrade_notes": notes,
    }
    _SERVICES.update(at=time.time(), data=data)
    return data


def health_data() -> dict[str, Any]:
    """The health report plus what only a signed-in reader may see: activity, findings in full, the last print."""
    report = health_report()
    for n, p in report["printers"].items():
        w = _w(n)
        p["activity"] = w.status()["activity"]
        p["findings"] = json.loads(JOBS.kv_get(f"health_findings:{n}") or "[]")
        p["power_device"] = w.p.power_device
        p["maintenance_items"] = len(w.p.maintenance)
        p["cooled_by"] = json.loads(JOBS.kv_get(f"cooled_by:{n}") or "null")
        p["cool_after"] = (w.p.cool_after_error_s, w.p.cool_after_cancel_s)
        p["timelapse"] = json.loads(JOBS.kv_get(f"timelapse:{n}") or "null")
        last = next(iter(JOBS.list(n, 1, states=("done", "failed"))), None)
        p["last_print"] = (
            {k: last.get(k) for k in ("name", "state", "finished_at")} if last else None
        )
    return report


def _cold_printers(now: float) -> set[str]:
    """Printers with a cold-room shutdown in the last 90 days."""
    return {
        n
        for n in WATCHERS
        if any(
            ev["kind"] == "klippy_shutdown"
            and (ev.get("data") or {}).get("cause") == "cold_room"
            for ev in STORE.query(n, since=now - 90 * 86400, limit=500)
        )
    }


async def health_page(request: Request) -> HTMLResponse:
    services = await _services()
    data = health_data()
    for n, p in data["printers"].items():
        p["clock_skew_s"] = (services.get("skew") or {}).get(n)
    data["setup"] = setup_gaps.gaps(
        CFG, services.get("unpriced") or [], _cold_printers(time.time())
    )
    return HTMLResponse(
        healthpage.render(
            data,
            services,
            token=request.query_params.get("token"),
            inbox_count=await _inbox_count(request),
        )
    )


def _latest_snapshot(printer: str) -> str | None:
    d = CFG.storage_dir / "snapshots" / printer
    shots = (
        sorted(d.glob("*.jpg"), key=lambda f: f.stat().st_mtime) if d.is_dir() else []
    )
    return str(shots[-1].relative_to(CFG.storage_dir)) if shots else None


async def status_data() -> dict[str, Any]:
    """What /status shows: the health report plus what only an authenticated reader may see (job names, queue)."""
    await _read_mains(60)
    report = health_report()
    for n, p in report["printers"].items():
        active = JOBS.find_active(n)
        p["job"] = active["name"] if active else None
        p["material"] = JOBS.kv_get(f"loaded_material:{n}")
        p["queue_jobs"] = [
            {
                "id": j["id"],
                "move_to": _move_targets(j),
                "blocked": bool(j.get("slice_blockers")),
                "name": j["name"],
                "material": j["material"],
                "est_seconds": _total_est(j),
            }
            for j in JOBS.queue(n)
        ]
        p["snapshot"] = _latest_snapshot(n)
        p["activity"] = _w(n).status()["activity"]
        p["waiting"] = next(
            (j["name"] for j in JOBS.list(n, 10, states=("awaiting_approval",))), None
        )
        p["bed_since"] = BED.state(n)["since"]
        p["down_since"] = _down_since(n, time.time())
        p["powered_off"] = _powered_off(n)
        p["plug_unreadable"] = _w(n).mains == "unreadable"
        last = CONFIGS.last_change(n, _w(n).p.config_ignore)
        p["config_changed"] = (
            last if last and time.time() - last["at"] < CONFIG_RECENT_S else None
        )
    up = await upkeep_report()
    report["reorder"], report["drying"] = up["reorder"], up["drying"]
    report["forecast"] = up.get("forecast") or []
    report["batches"] = _open_batches()
    report["away"] = presence.away()
    now = time.time()
    report["plan"] = {
        n: plan.describe(r, now)[:5] for n, r in (await _week_plan(now)).items() if r
    }
    report["week"] = digest.summary(
        JOBS.since(time.time() - digest.WEEK_S), up, time.time()
    )
    return report


def _open_batches(days: float = 14) -> list[dict[str, Any]]:
    """Batches from the last `days` with a job not yet finished."""
    out = []
    for k, v in JOBS.kv_prefix("batch:").items():
        info = json.loads(v)
        if info.get("created", 0) < time.time() - days * 86400:
            continue
        st = batch_status(k.split(":", 1)[1])
        if st["done"] + st["failed"] < st["total"]:
            out.append(
                {f: st[f] for f in ("name", "done", "failed", "total", "remaining_s")}
            )
    return out


async def _inbox_count(request: Request) -> int | None:
    return len(await _inbox_prompts(time.time())) if _operator(request) else None


def _by_location(data: dict[str, Any], request: Request) -> dict[str, Any]:
    """`?location=` keeps only that location's printers; the list of locations goes along for the chips."""
    places = sorted({w.p.location for w in WATCHERS.values() if w.p.location})
    loc = request.query_params.get("location")
    if loc in places:
        data["printers"] = {
            n: p for n, p in data["printers"].items() if WATCHERS[n].p.location == loc
        }
    data["locations"], data["location"] = places, loc if loc in places else None
    return data


async def status_page(request: Request) -> HTMLResponse:
    return HTMLResponse(
        status.render(
            _by_location(await status_data(), request),
            csrf=stage.csrf_token(CFG.api_token),
            token=request.query_params.get("token"),
            inbox_count=await _inbox_count(request),
            operator=_operator(request),
        )
    )


async def history_page(request: Request) -> Response:
    """`/history`: past prints with filters. A signed-in operator can label an unlabelled print (kept under Recent,
    with Undo) or reprint one (queued; it starts only on a tap)."""
    q = request.query_params
    printer = q.get("printer") if q.get("printer") in WATCHERS else None
    which = str(q.get("outcome") or "all")
    if which not in historypage.OUTCOMES:
        which = "all"
    try:
        days = max(1, min(365, int(q.get("days") or 30)))
    except ValueError:
        days = 30
    operator = _operator(request)
    message = error = None
    code = 200
    if request.method == "POST":
        if not operator:
            return HTMLResponse("sign in first", status_code=403)
        form, refused = await _stage_form(request)
        action, jid = str(form.get("action") or ""), str(form.get("job_id") or "")
        try:
            if refused:
                raise PermissionError(refused)
            job = JOBS.get(jid)
            if action == "reprint":
                res = await reprint(jid, "the history page")
                message = f"{job['name']}: queued again on {job['printer']} ({res.get('queue', {}).get('action', 'queued')})."
            elif action == "good" or action in outcome.REASONS:
                label_job(
                    jid,
                    "good" if action == "good" else "failed",
                    None if action == "good" else action,
                    "the history page",
                )
                inbox.remember(
                    JOBS,
                    {
                        "at": time.time(),
                        "action": f"PRINT_WARDEN_OUTCOME_{jid}:{action}",
                        "verb": "OUTCOME",
                        "arg": f"{jid}:{action}",
                        "via": "the history page",
                        "choice": "Good"
                        if action == "good"
                        else f"Failed: {action.replace('_', ' ')}",
                        "title": f"{job['name']} on {job['printer']}",
                        "refused": None,
                    },
                )
                message = f"{job['name']}: labelled {action.replace('_', ' ')} (Undo is under Recent in the inbox)."
            else:
                raise ValueError(f"unknown action {action!r}")
        except PermissionError as e:
            error, code = str(e), 403
        except (KeyError, ValueError, httpx.HTTPError) as e:
            error, code = str(e).strip("'"), 409
    rows = [
        _job_public(j)
        for j in reversed(JOBS.since(time.time() - days * 86400))
        if j["state"] in ("printing", "done", "failed") and not calibration.is_fault(j)
    ]
    return HTMLResponse(
        historypage.render(
            rows,
            list(WATCHERS),
            printer,
            which,
            days,
            csrf=stage.csrf_token(CFG.api_token),
            token=q.get("token"),
            operator=operator,
            inbox_count=await _inbox_count(request),
            message=message,
            error=error,
        ),
        status_code=code,
    )


SIGNOFF: dict[str, Any] = {"run": None}
"""The sign-off page's current or last run: what, its output lines, done and rc."""


def _signoff_results() -> validate.Results:
    return validate.Results.load(CFG.storage_dir / "validation.json")


def _signoff_warden() -> Any:
    """The warden as `print-warden validate` reaches it: its own MCP endpoint on the loopback, with the API token."""
    return validate.McpWarden(f"http://127.0.0.1:{CFG.port}", CFG.api_token)


async def _signoff_run(
    what: str, n: int | None, printer: str, setup: bool, by: str | None, offer: bool
) -> int:
    """A row's run (`validate <n> [--setup] --by`) or, with `n` None, `validate stage [--offer]`, its output kept in
    SIGNOFF for the page."""
    run: dict[str, Any] = {"what": what, "lines": [], "done": False, "rc": None}
    SIGNOFF["run"] = run
    results = _signoff_results()
    rc = 1
    try:
        async with _signoff_warden() as w:
            if n is None:
                ctx = validate.Ctx(CFG, w, printer, {}, results)
                job = await validate._cube_job(ctx)
                run["lines"].append(
                    f"staged {job['name']} as job {job['id']} on {printer}"
                )
                if offer:
                    await w.call("request_start", job_id=job["id"])
                    run["lines"].append(
                        "Start offer sent: tap Start on the phone or in the inbox."
                    )
                results.save()
                rc = 0
            else:
                ctx = validate.Ctx(
                    CFG, w, printer, results.scratch(n, printer), results, by
                )
                rc = await validate.run_row(
                    n, ctx, setup, None, lambda _: True, run["lines"].append
                )
    except (httpx.HTTPError, OSError, ExceptionGroup, validate.WardenError) as e:
        while isinstance(e, ExceptionGroup) and e.exceptions:
            e = e.exceptions[0]
        run["lines"].append(f"cannot reach the warden's own MCP endpoint: {e}")
    except Exception as e:  # the page shows it; the warden goes on
        log.exception("sign-off run failed")
        run["lines"].append(f"failed: {e}")
    run["done"], run["rc"] = True, rc
    return rc


def _signoff_start(
    what: str, n: int | None, printer: str, setup: bool, by: str | None, offer: bool
) -> None:
    SIGNOFF["task"] = asyncio.get_running_loop().create_task(
        _signoff_run(what, n, printer, setup, by, offer)
    )


async def signoff_page(request: Request) -> Response:
    """`/signoff`: the sign-off rows per printer. A signed-in operator runs, signs or marks them n/a, and stages a
    test cube; a run goes on in the warden and its output shows at the top."""
    operator = _operator(request)
    message = error = None
    code = 200
    if request.method == "POST":
        if not operator:
            return HTMLResponse("sign in first", status_code=403)
        form, refused = await _stage_form(request)
        action = str(form.get("action") or "")
        printer = str(form.get("printer") or "")
        by = str(form.get("by") or "").strip()[:8]
        try:
            if refused:
                raise PermissionError(refused)
            if printer not in CFG.printers:
                raise ValueError(f"unknown printer {printer!r}")
            run = SIGNOFF["run"]
            if run and not run["done"]:
                raise ValueError(
                    f"{run['what']} is still running; wait for it to finish"
                )
            n = -1
            if action != "stage":
                n = int(str(form.get("row") or "-1"))
                if n not in validate.TITLES:
                    raise ValueError(f"no row {n}")
            results = _signoff_results()
            if action == "na":
                why = str(form.get("why") or "").strip()
                if not why:
                    raise ValueError("say why the row does not apply")
                results.record(n, printer, {"result": "na", "why": why})
                message = f"Row {n} on {printer}: n/a ({why})."
            elif action == "sign":
                row, e = validate.ROWS[n], results.get(n, printer)
                if not by:
                    raise ValueError("your initials sign the row")
                if row.check and not (e and e["result"] == "pass"):
                    raise ValueError(f"row {n} has checks: run them to sign it")
                results.record(n, printer, {"result": "signed", "by": by})
                message = f"Row {n} on {printer}: signed {by}."
            elif action == "run":
                if not by:
                    raise ValueError("your initials sign the row when its checks pass")
                setup = bool(form.get("setup"))
                _signoff_start(
                    f"Row {n} on {printer}" + (" with its setup" if setup else ""),
                    n, printer, setup, by, False,
                )  # fmt: skip
                message = f"Row {n} is running on {printer}; this page refreshes until it finishes."
            elif action == "stage":
                offer = bool(form.get("offer"))
                _signoff_start(
                    f"A test cube on {printer}" + (" with its Start offer" if offer else ""),
                    None, printer, False, None, offer,
                )  # fmt: skip
                message = f"Staging a test cube on {printer}."
            else:
                raise ValueError(f"unknown action {action!r}")
            if by:
                results.data["last_by"] = by
            results.save()
        except PermissionError as e:
            error, code = str(e), 403
        except ValueError as e:
            error, code = str(e), 409
    return HTMLResponse(
        signoffpage.render(
            list(CFG.printers),
            _signoff_results(),
            SIGNOFF["run"],
            csrf=stage.csrf_token(CFG.api_token) if operator else None,
            token=request.query_params.get("token"),
            inbox_count=await _inbox_count(request),
            message=message,
            error=error,
        ),
        status_code=code,
    )


async def signoff_report(request: Request) -> Response:
    """`/signoff/report`: the rows left per printer and the sign-off table, as Markdown to save or paste."""
    results = _signoff_results()
    return Response(
        signoffpage.report(list(CFG.printers), results, validate.report(CFG, results)),
        media_type="text/markdown",
        headers={
            "content-disposition": f'attachment; filename="signoff-{time.strftime("%Y%m%d")}.md"'
        },
    )


async def ntfy_tap(request: Request) -> JSONResponse:
    """A button on an ntfy notification: a signed, one-time token for one prompt's action. It is refused when the
    signature or expiry is wrong, when it was used before, or when the prompt is no longer open; otherwise it is the
    phone's tap (`via` "ntfy tap")."""
    token = (await request.body()).decode(errors="replace").strip()
    action = ntfy.check(ntfy.secret(JOBS), token) if token else None
    if not action:
        return JSONResponse(
            {"ok": False, "error": "invalid or expired"}, status_code=403
        )
    used = "tap_used:" + token.rsplit(".", 1)[-1][:32]
    if JOBS.kv_get(used):
        return JSONResponse({"ok": False, "error": "already used"}, status_code=409)
    allowed = {
        a[0] for p in await _inbox_prompts(time.time()) for a in p.get("actions") or []
    }
    if action not in allowed:
        return JSONResponse(
            {"ok": False, "error": "that prompt was already answered or withdrawn"},
            status_code=409,
        )
    JOBS.kv_set(used, str(time.time()))
    refused = await _on_ha_action(action, {}, via="ntfy tap")
    return JSONResponse(
        {"ok": not refused, "error": refused}, status_code=409 if refused else 200
    )


def _move_targets(job: dict[str, Any]) -> list[str]:
    """The other printers a queued job could move to: sliceable there, with its material configured, and loaded when
    the warden knows what is loaded."""
    out = []
    for n, w in WATCHERS.items():
        if n == job["printer"] or not w.p.machine:
            continue
        mat = str(job.get("material") or "").upper()
        if (
            mat not in w.p.filaments
            or str(job.get("quality") or "").lower() not in w.p.processes
        ):
            continue
        loaded = JOBS.kv_get(f"loaded_material:{n}")
        if loaded and loaded.upper() != mat:
            continue
        out.append(n)
    return out


async def _move_job(jid: str, to: str, via: str) -> dict[str, Any]:
    """Slice a queued job's model again for printer `to` with the same settings, queue it there, and skip the old one
    (kept under Recent, so Undo brings it back). The new job starts only on a tap, like any job."""
    job = JOBS.get(jid)
    if job["state"] != "staged":
        raise ValueError(f"{job['name']} is {job['state']}, no longer queued")
    if to not in _move_targets(job):
        raise ValueError(
            f"{job['name']} cannot move to {to}: material, quality or slicer setup does not fit"
        )
    stl = Path(job.get("stl") or "")
    if not stl.is_file():
        raise ValueError(f"the model of {job['name']} is gone; submit it again")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    copy = UPLOADS / f"moved_{jid}_{stl.name}"
    shutil.copyfile(stl, copy)
    new = await _submit_job(
        printer=to,
        model=copy.name,
        material=job["material"],
        quality=job.get("quality") or "standard",
        name=job["name"],
        overrides=job.get("overrides") or None,
        copies=int(job.get("copies") or 1),
        orient=bool(job.get("orient")),
        offer=bool(job.get("offer")),
    )
    JOBS.note(
        new["id"],
        f"moved from {job['printer']} (job {jid}) by {via}",
        **{
            k: job.get(k)
            for k in ("source_url", "source_title", "author", "license")
            if job.get(k)
        },
    )
    await _skip_job(jid, f"moved to {to} ({via}) as job {new['id']}")
    inbox.remember(
        JOBS,
        {
            "at": time.time(),
            "action": f"PRINT_WARDEN_SKIP_{jid}",
            "verb": "SKIP",
            "arg": jid,
            "via": via,
            "choice": f"Moved to {to}",
            "title": f"{job['name']} on {job['printer']}",
            "refused": None,
        },
    )
    return new


async def queue_page(request: Request) -> Response:
    """`/queue`: a signed-in operator reorders, offers or skips a staged job from `/status`. Nothing here starts a
    print; a Skip is kept under Recent in the inbox, with Undo."""
    if not _operator(request):
        return HTMLResponse("sign in first", status_code=403)
    form, refused = await _stage_form(request)
    action, jid = str(form.get("action") or ""), str(form.get("job_id") or "")
    message = error = None
    code = 200
    try:
        if refused:
            raise PermissionError(refused)
        job = JOBS.get(jid)
        if job["state"] != "staged":
            raise ValueError(f"{job['name']} is {job['state']}, no longer queued")
        order = [j["id"] for j in JOBS.queue(job["printer"])]
        i = order.index(jid)
        if action in ("up", "down", "top"):
            to = {"up": i - 1, "down": i + 1, "top": 0}[action]
            move_job(jid, max(0, to))
            message = f"{job['name']}: moved to position {max(0, to) + 1} on {job['printer']}."
        elif action == "move":
            dest = str(form.get("to") or "")
            new = await _move_job(jid, dest, "the queue on /status")
            message = (
                f"{job['name']}: sliced for {dest} and queued there"
                + (
                    f" ({'; '.join(new['slice_blockers'])})"
                    if new.get("slice_blockers")
                    else ""
                )
                + ". Undo is under Recent in the inbox."
            )
        elif action == "offer":
            await request_start(jid)
            message = f"{job['name']}: offered on the phone and in the inbox."
        elif action == "skip":
            await _skip_job(jid, "skipped from the queue on /status")
            inbox.remember(
                JOBS,
                {
                    "at": time.time(),
                    "action": f"PRINT_WARDEN_SKIP_{jid}",
                    "verb": "SKIP",
                    "arg": jid,
                    "via": "the queue on /status",
                    "choice": "Skip",
                    "title": f"{job['name']} on {job['printer']}",
                    "refused": None,
                },
            )
            message = f"{job['name']}: skipped (Undo is under Recent in the inbox)."
        else:
            raise ValueError(f"unknown action {action!r}")
    except PermissionError as e:
        error, code = str(e), 403
    except (KeyError, ValueError, OSError, httpx.HTTPError) as e:
        error, code = str(e).strip("'"), 409
    return HTMLResponse(
        status.render(
            await status_data(),
            csrf=stage.csrf_token(CFG.api_token),
            message=message,
            error=error,
            inbox_count=await _inbox_count(request),
            operator=True,
        ),
        status_code=code,
    )


async def bed_clear_page(request: Request) -> HTMLResponse:
    """The /status page's Bed cleared button: the phone's tap, from a browser that holds the token."""
    _, refused = await _stage_form(request)
    printer = request.path_params["printer"]
    message = error = None
    code = 200
    if refused:
        error, code = refused, 403
    elif printer not in WATCHERS:
        error, code = f"no printer {printer}", 404
    else:
        try:
            await _w(printer).mark_clear("the /status page")
            offered = await advance_queue(printer)
            message = f"{printer}: bed cleared." + (
                " The next job is offered on the phone."
                if offered.get("action") == "offered"
                else ""
            )
        except ValueError as e:
            error, code = f"{printer}: {e}", 409
    return HTMLResponse(
        status.render(
            await status_data(),
            csrf=stage.csrf_token(CFG.api_token),
            token=request.query_params.get("token"),
            message=message,
            error=error,
            inbox_count=await _inbox_count(request),
        ),
        status_code=code,
    )


def _operator(request: Request) -> bool:
    """The browser is signed in as the operator (the API token is not enough)."""
    return signin.cookie_ok(request.cookies.get(signin.COOKIE), CFG.operator_password)


_LIVE = {
    "START": ("awaiting_approval",),
    "FIRSTLAYER": ("printing", "paused"),
    "CANCEL": ("printing", "paused"),
    "PAUSE": ("printing",),
    "RESUME": ("printing", "paused"),
}
"""A prompt with one of these verbs is stale once its job has left these states."""


def _stale(acts: list[list[str]]) -> bool:
    for a in acts:
        verb, _, jid = a[0].removeprefix("PRINT_WARDEN_").partition("_")
        if verb in _LIVE:
            try:
                return JOBS.get(jid)["state"] not in _LIVE[verb]
            except KeyError:
                return True
    return False


async def _inbox_prompts(now: float) -> list[dict[str, Any]]:
    """The inbox: open prompts, minus those whose job has moved on (withdrawn from the phone too); an expired Start
    turned into Offer again; and a job still awaiting approval with no prompt left (a refused tap) gets Offer again."""
    out, offered = [], set()
    for p in inbox.open_prompts(JOBS, now):
        acts = p.get("actions") or []
        if _stale(acts):
            inbox.clear(JOBS, p["tag"])
            if HA:
                await HA.clear_notification(p["tag"])
            continue
        start = next((a for a in acts if a[0].startswith("PRINT_WARDEN_START_")), None)
        if start:
            jid = start[0].removeprefix("PRINT_WARDEN_START_")
            job = JOBS.get(jid)
            offered.add(jid)
            if policy.approval_expired(job, now, CFG.approval_ttl_minutes):
                p = {
                    **p,
                    "actions": [
                        [f"PRINT_WARDEN_REOFFER_{jid}", "Offer again"],
                        *(a for a in acts if a is not start),
                    ],
                    "note": "This offer expired. Offer again sends a fresh one.",
                }
        out.append(p)
    for job in JOBS.list(limit=50, states=("awaiting_approval",)):
        if job["id"] in offered:
            continue
        out.append(
            {
                "tag": f"reoffer:{job['id']}",
                "title": "Start print?",
                "message": f"{job['name']} on {job['printer']} is waiting for a Start tap, but its offer is gone.",
                "actions": [
                    [f"PRINT_WARDEN_REOFFER_{job['id']}", "Offer again"],
                    [f"PRINT_WARDEN_SKIP_{job['id']}", "Skip"],
                ],
                "image": _job_public(job).get("preview_url"),
                "at": job.get("approval_requested_at") or job["updated"],
            }
        )
    return out


async def inbox_page(request: Request) -> Response:
    """`/inbox`: the waiting prompts with their buttons. A button is the phone's tap, for a signed-in operator only."""
    if not _operator(request):
        if request.method == "GET":
            return RedirectResponse("/signin?next=/inbox", status_code=303)
        return HTMLResponse("sign in first", status_code=403)
    csrf = stage.csrf_token(CFG.api_token)
    message = error = None
    code = 200
    if request.method == "POST":
        form, refused = await _stage_form(request)
        action = str(form.get("action") or "")
        undo = str(form.get("undo") or "")
        allowed = {
            a[0]
            for p in await _inbox_prompts(time.time())
            for a in p.get("actions") or []
        }
        if refused:
            error, code = refused, 403
        elif undo:
            entry = inbox.answer(JOBS, undo)
            why = _undo_why(entry) if entry else "that answer is gone"
            if why is not None or not entry:
                error, code = f"can't undo: {why or 'not undoable'}", 409
            else:
                await _undo(entry, "the web inbox")
                message = f"Undone: {entry.get('choice')}."
        elif action not in allowed:
            error, code = "that prompt was already answered or withdrawn", 409
        else:
            reply = str(form.get("reply") or "").strip()
            error = await _on_ha_action(
                action, {"reply_text": reply} if reply else {}, via="the web inbox"
            )
            message = None if error else "Done."
            code = 409 if error else 200
    return HTMLResponse(
        inbox.render(
            status.CSS,
            await _inbox_prompts(time.time()),
            csrf,
            message=message,
            error=error,
            answers=_recent_answers(time.time()),
        ),
        status_code=code,
    )


SIGNIN_LIMIT = signin.Limiter()


async def signin_page(request: Request) -> Response:
    csrf = stage.csrf_token(CFG.api_token)
    target = signin.safe_next(request.query_params.get("next"))
    enabled = bool(CFG.operator_password)
    if request.method == "GET" or not enabled:
        return HTMLResponse(signin.page(status.CSS, csrf, target, enabled=enabled))
    form, refused = await _stage_form(request)
    target = signin.safe_next(str(form.get("next") or ""))
    wait = SIGNIN_LIMIT.locked()
    if refused or wait:
        why = refused or f"too many wrong passwords; try again in {wait / 60:.0f} min"
        return HTMLResponse(
            signin.page(status.CSS, csrf, target, why), status_code=429 if wait else 403
        )
    if not signin.password_ok(str(form.get("password") or ""), CFG.operator_password):
        SIGNIN_LIMIT.failed()
        log.warning(
            "operator sign-in: wrong password from %s",
            request.client.host if request.client else "?",
        )
        return HTMLResponse(
            signin.page(status.CSS, csrf, target, "wrong password"), status_code=401
        )
    SIGNIN_LIMIT.reset()
    out = RedirectResponse(target, status_code=303)
    out.set_cookie(
        signin.COOKIE,
        signin.cookie_value(str(CFG.operator_password)),
        max_age=int(signin.DAYS * 86400),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return out


async def signout(request: Request) -> Response:
    _, refused = await _stage_form(request)
    if refused:
        return HTMLResponse(refused, status_code=403)
    out = RedirectResponse("/signin", status_code=303)
    out.delete_cookie(signin.COOKIE)
    return out


def _stage_choices() -> dict[str, list[str]]:
    places = sorted({w.p.location for w in WATCHERS.values() if w.p.location})
    return {
        "where": [*WATCHERS, *places, *(["any"] if len(WATCHERS) > 1 else [])],
        "materials": sorted({m for w in WATCHERS.values() for m in w.p.filaments}),
        "qualities": sorted({q for w in WATCHERS.values() for q in w.p.processes}),
    }


def _same_origin(request: Request) -> bool:
    """A browser's Origin (or Referer) must name this host; a client that sends neither is let through (it already
    holds the token)."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin or origin == "null":
        return not request.headers.get("origin")
    return httpx.URL(origin).netloc.decode() == request.headers.get("host", "")


async def _stage_form(request: Request) -> tuple[Any, str | None]:
    """The posted form after the CSRF and origin checks, or the reason it is refused."""
    form = await request.form()
    if not _same_origin(request) or not stage.csrf_ok(
        str(form.get("csrf") or ""), CFG.api_token
    ):
        return form, "this form expired or came from another page; reload and try again"
    return form, None


async def _spools_data() -> dict[str, Any]:
    stock = await _spoolman().spools()
    weighed = _weighed_at([sp["id"] for sp in stock])
    now = time.time()
    for sp in stock:
        sp["weighed_days"] = (
            (now - weighed[sp["id"]]) / 86400 if sp["id"] in weighed else None
        )
    by_id = {sp["id"]: sp for sp in stock}
    loaded = {
        n: by_id.get(int(sid)) if (sid := JOBS.kv_get(f"active_spool:{n}")) else None
        for n in WATCHERS
    }
    on = {sp["id"] for sp in loaded.values() if sp}
    return {
        "loaded": loaded,
        "stock": [sp for sp in stock if sp["id"] not in on and not sp.get("archived")],
        "materials": sorted(
            {
                *checks.MATERIAL_TEMPS,
                *(m for w in WATCHERS.values() for m in w.p.filaments),
            }
        ),
        "printers": list(WATCHERS),
    }


async def home(request: Request) -> RedirectResponse:
    """The bare address leads to the status page, which does its own access check. A `?token=` goes along."""
    query = request.url.query
    return RedirectResponse("/status" + (f"?{query}" if query else ""), status_code=303)


async def spools_page(request: Request) -> HTMLResponse:
    token = request.query_params.get("token")
    csrf = stage.csrf_token(CFG.api_token)
    message = error = None
    status = 200
    if request.method == "POST":
        form, refused = await _stage_form(request)
        f = {k: str(v).strip() for k, v in form.items() if str(v).strip()}
        action = request.path_params["action"]
        who = "the /spools page"
        try:
            if refused:
                raise PermissionError(refused)
            if action == "register":
                r = await register_spool(
                    f["vendor"], f["material"], f["color"], who,
                    net_weight_g=float(f.get("net_weight_g", 1000)),
                    spool_weight_g=float(f["spool_weight_g"]) if "spool_weight_g" in f else None,
                    price=float(f["price"]) if "price" in f else None,
                    location=f.get("location"),
                )  # fmt: skip
                message = f"Registered {r['code']}: {r['spool']['name']}. Write {r['code']} on the spool."
            elif action == "weigh":
                r = await weigh_spool(
                    f["spool"],
                    float(f["gross_g"]),
                    who,
                    float(f["empty_g"]) if "empty_g" in f else None,
                )
                message = (
                    f"{r['code']}: {r['remaining_g']:.0f} g left (counted {r['counted_g']:.0f} g)."
                    + (f" {r['flag']}" if r["flag"] else "")
                )
            elif action == "swap":
                r = await swap_spool(
                    f["printer"], f["spool"], who,
                    float(f["outgoing_gross_g"]) if "outgoing_gross_g" in f else None,
                )  # fmt: skip
                message = f"{r['active_spool']['code']} is on {r['printer']}." + (
                    " " + "; ".join(r["warnings"]) + "." if r["warnings"] else ""
                )
            elif action == "price":
                r = await price_spool(f["spool"], float(f["price"]), who)
                message = (
                    f"{r['code']} priced {r['price']:.2f}; its next prints get a cost."
                )
            elif action == "move":
                r = await move_spool_use(
                    f["from_spool"], f["to_spool"], float(f["grams"]), who
                )
                message = (
                    f"Moved {r['grams']:g} g of use: {r['from']['code']} now has {r['from']['remaining_g']:.0f} g, "
                    f"{r['to']['code']} {r['to']['remaining_g']:.0f} g."
                )
            elif action == "retire":
                r = await retire_spool(f["spool"], who)
                message = f"{r['code']} retired." + (
                    f" {r['flag']}." if r["flag"] else ""
                )
            else:
                raise ValueError(f"unknown action {action!r}")
        except PermissionError as e:
            error, status = str(e), 403
        except (KeyError, ValueError, httpx.HTTPError) as e:
            error, status = f"{action}: {e or type(e).__name__}", 400
    try:
        data = await _spools_data()
    except (ValueError, httpx.HTTPError) as e:
        return HTMLResponse(stage.done(f"Spoolman: {e}", token), status_code=503)
    return HTMLResponse(
        spoolpage.render(data, csrf, token, message, error), status_code=status
    )


async def stage_page(request: Request) -> HTMLResponse:
    token = request.query_params.get("token")
    csrf = stage.csrf_token(CFG.api_token)
    if request.method == "GET":
        return HTMLResponse(stage.form(_stage_choices(), csrf, token))
    length = request.headers.get("content-length") or "0"
    if not length.isdigit() or int(length) > MAX_MODEL_BYTES + 65536:
        return HTMLResponse(
            stage.form(_stage_choices(), csrf, token, "file too large"), status_code=413
        )
    form, refused = await _stage_form(request)
    last = {
        k: str(form.get(k) or "")
        for k in ("url", "page_file", "where", "material", "quality", "copies", "plate")
    }
    if refused:
        return HTMLResponse(
            stage.form(_stage_choices(), csrf, token, refused, last), status_code=403
        )
    try:
        f = form.get("file")
        if isinstance(f, UploadFile) and f.filename:
            model = _model_name(f.filename)
            data = await f.read()
            if len(data) > MAX_MODEL_BYTES:
                raise ValueError("file too large")
            UPLOADS.mkdir(parents=True, exist_ok=True)
            (UPLOADS / model).write_bytes(data)
        elif last["url"]:
            model = last["url"]
        else:
            raise ValueError("choose a file or give a link")
        job = await _submit_job(
            last["where"],
            model,
            last["material"],
            last["quality"] or "standard",
            copies=int(last["copies"] or 1),
            plate=int(last["plate"] or 1),
            offer=False,
            file=last["page_file"] or None,
        )
    except (
        ValueError,
        KeyError,
        FileNotFoundError,
        httpx.HTTPError,
        RuntimeError,
    ) as e:
        return HTMLResponse(
            stage.form(_stage_choices(), csrf, token, str(e) or type(e).__name__, last),
            status_code=400,
        )
    JOBS.kv_set(f"staged_page:{job['id']}", "1")
    JOBS.note(job["id"], "staged from the /stage page")
    return HTMLResponse(stage.sliced(job, csrf, token))


async def _staged_job(request: Request) -> tuple[dict[str, Any] | None, str | None]:
    form, refused = await _stage_form(request)
    if refused:
        return None, refused
    job_id = str(form.get("job_id") or "")
    if not JOBS.kv_get(f"staged_page:{job_id}"):
        return None, "that job was not staged from this page"
    job = JOBS.get(job_id)
    if job["state"] != "staged" or job.get("offer"):
        return (
            None,
            f"{job['name']} is already {'queued' if job.get('offer') else job['state']}",
        )
    return job, None


async def stage_queue(request: Request) -> HTMLResponse:
    token = request.query_params.get("token")
    job, why = await _staged_job(request)
    if job is None:
        return HTMLResponse(stage.done(why or "", token), status_code=400)
    JOBS.note(job["id"], "queued from the /stage page", offer=1)
    res = await advance_queue(job["printer"])
    if res.get("action") == "offered" and res.get("job_id") == job["id"]:
        msg = f"{job['name']} is offered on {job['printer']}: tap Start on the phone."
    else:
        msg = f"{job['name']} is queued on {job['printer']}; it is offered when the printer is free ({res.get('why') or 'next in line'})."
    return HTMLResponse(stage.done(msg, token))


async def stage_discard(request: Request) -> HTMLResponse:
    token = request.query_params.get("token")
    job, why = await _staged_job(request)
    if job is None:
        return HTMLResponse(stage.done(why or "", token), status_code=400)
    await skip_job(job["id"], "discarded on the /stage page")
    return HTMLResponse(stage.done(f"{job['name']} discarded.", token))


async def expire_approvals(now: float | None = None) -> list[str]:
    """Return unanswered start requests older than the TTL to staged and withdraw their phone notifications."""
    now = now or time.time()
    expired = []
    for job in JOBS.list(None, 200, ("awaiting_approval",)):
        w = WATCHERS.get(job["printer"])
        if (w and w.start_lock.locked()) or not policy.approval_expired(
            job, now, CFG.approval_ttl_minutes
        ):
            continue
        JOBS.transition(job["id"], "staged", "approval request expired")
        expired.append(job["id"])
        if HA:
            await HA.clear_notification(f"print_warden_{job['id']}")
    return expired


async def release_planned(now: float | None = None) -> list[str]:
    """Offer the head of each queue whose planned slot (policy.plan_offers) has come."""
    now = time.time() if now is None else now
    out = []
    for n in WATCHERS:
        hold = JOBS.kv_get(f"plan_hold:{n}")
        if hold and float(hold) <= now:
            JOBS.kv_delete(f"plan_hold:{n}")
            await advance_queue(n)
            out.append(n)
    return out


async def housekeeping(interval_s: float = 60) -> None:
    last_prune = 0.0
    while True:
        try:
            await expire_approvals()
            await release_planned()
            if time.time() - last_prune > 86400:
                last_prune = time.time()
                rows = STORE.prune(CFG.keep_days)
                files = await asyncio.to_thread(
                    retention.prune_files, CFG.storage_dir, CFG.keep_days
                )
                log.info("retention: %d events, %d files pruned", rows, files)
        except Exception:
            log.exception("housekeeping")
        await asyncio.sleep(interval_s)


_PRICES: dict[str, Any] = {"at": 0.0, "prices": ()}
PRICE_CACHE_S = 900


async def _prices(now: float) -> tuple[plan.Price, ...]:
    """The price forecast the plan uses (energy.plan_by_price), read at most every 15 minutes."""
    en = CFG.energy
    entity = en.price_forecast_entity or en.price_entity
    if not (en.plan_by_price and entity and HA):
        return ()
    if now - _PRICES["at"] > PRICE_CACHE_S:
        st = await HA.state_full(entity)
        _PRICES.update(
            at=now, prices=plan.parse_forecast((st or {}).get("attributes") or {}, now)
        )
    return tuple(_PRICES["prices"])


def _lane(name: str, now: float, prices: tuple[plan.Price, ...] = ()) -> plan.Lane:
    w = WATCHERS[name]
    left = _print_left_s(name)
    busy = w.status().get("state") in ("printing", "paused")
    return plan.Lane(
        printer=name,
        free_at=now + (left or 0) if busy else now,
        needs_clearing=busy or BED.state(name)["state"] == "occupied",
        finish_window=w.p.finish_window,
        quiet_hours=CFG.quiet_hours,
        auto_start=w.p.auto_start,
        auto_start_hours=w.p.auto_start_hours,
        prices=prices,
        max_delay_s=CFG.energy.plan_max_delay_hours * 3600,
    )


async def _week_plan(now: float) -> dict[str, list[dict[str, Any]]]:
    queues = {
        n: [
            {
                "id": j["id"],
                "name": j["name"],
                "est_s": _total_est(j),
                "offered": True,
            }
            for j in JOBS.list(n, 5, ("awaiting_approval",))
        ]
        + [
            {"id": j["id"], "name": j["name"], "est_s": _total_est(j)}
            for j in JOBS.queue(n)
            if j["offer"]
        ]
        for n in WATCHERS
    }
    prices = await _prices(now)
    return plan.plan([_lane(n, now, prices) for n in WATCHERS], queues, now)


@mcp.tool()
async def plan_week() -> dict[str, Any]:
    """When each queued job would start and finish, per printer: after the current print and a bed-clearing gap, in
    queue order, at the first slot whose finish falls in the printer's finish_window and whose start is outside quiet
    hours (or, with auto_start, inside auto_start_hours), with what each job waits for. With energy.plan_by_price a
    job may wait up to energy.plan_max_delay_hours for a slot whose forecast power price is 10 % lower. Read-only. With
    policy.plan_offers the queue holds each offer until its planned slot."""
    now = time.time()
    rows = await _week_plan(now)
    return {
        "plan_offers": CFG.plan_offers,
        "printers": {
            n: [
                {
                    **r,
                    "start_at": datetime.fromtimestamp(r["start"])
                    .astimezone()
                    .isoformat()
                    if r["start"]
                    else None,
                    "finish_at": datetime.fromtimestamp(r["finish"])
                    .astimezone()
                    .isoformat()
                    if r["finish"]
                    else None,
                }
                for r in lanes
            ]
            for n, lanes in rows.items()
        },
        "lines": {n: plan.describe(r, now) for n, r in rows.items()},
    }


_PUBLISHED: dict[str, tuple[str, dict[str, Any]]] = {}
_PUBLISHED_AT = 0.0
REPUBLISH_S = 300


def _print_left_s(name: str) -> float | None:
    w = WATCHERS[name]
    st = w.status()
    if st.get("state") not in ("printing", "paused"):
        return None
    active = JOBS.find_active(name)
    elapsed = (st.get("print_duration_min") or 0) * 60
    pct = st.get("progress_pct") or 0
    if active and active.get("est_seconds"):
        prep = 0.0
        if not elapsed and active.get("started_at"):  # still heating or probing
            prep = max(0.0, _prep_s(name) - (time.time() - active["started_at"]))
        return max(0.0, _corrected_est(active) - elapsed) + prep
    return elapsed * (100 - pct) / pct if pct > 5 else None


UPKEEP_REPEAT_S = 86400


def _maintenance(printer: str, now: float | None = None) -> list[dict[str, Any]]:
    """The printer's maintenance items; an item seen for the first time starts counting now."""
    now = now or time.time()
    items = _w(printer).p.maintenance
    resets: dict[str, float] = {}
    for item in items:
        key = f"maint_reset:{printer}:{item}"
        if (v := JOBS.kv_get(key)) is None:
            JOBS.kv_set(key, str(now))
            v = str(now)
        resets[item] = float(v)
    if not items:
        return []
    jobs = JOBS.since(min(resets.values()) - 30 * 86400, printer)
    return upkeep.maintenance(printer, items, jobs, resets, now)


def record_maintenance(printer: str, item: str, done_by: str) -> dict[str, Any]:
    if item not in _w(printer).p.maintenance:
        raise ValueError(f"{printer} has no maintenance item {item!r}")
    JOBS.kv_set(f"maint_reset:{printer}:{item}", str(time.time()))
    JOBS.kv_set(f"upkeep_alerted:maint:{printer}:{item}", "0")
    STORE.add(Event(printer, "maintenance_done", "info", f"{item} done ({done_by})"))
    return next(m for m in _maintenance(printer) if m["item"] == item)


def record_dried(spool_id: int, done_by: str) -> dict[str, Any]:
    JOBS.kv_set(f"dried:{spool_id}", str(time.time()))
    JOBS.kv_set(f"upkeep_alerted:dry:{spool_id}", "0")
    return {"spool_id": spool_id, "dried_by": done_by}


FORECAST_DAYS = 30


async def upkeep_report(now: float | None = None) -> dict[str, Any]:
    """Reorder, drying and maintenance findings; Spoolman's part is skipped (with the reason) when it cannot be read."""
    now = now or time.time()
    out: dict[str, Any] = {
        "reorder": [],
        "drying": [],
        "maintenance": [m for n in WATCHERS for m in _maintenance(n, now)],
        "weigh": [],
        "forecast": [],
        "dry_boxes": [],
        "unpriced": [],
        "not_set_up": upkeep.not_set_up(
            {n: len(w.p.maintenance) for n, w in WATCHERS.items()},
            bool(SPOOLMAN),
            CFG.upkeep.weigh_every_days,
        ),
    }
    if HA and CFG.upkeep.dry_boxes:
        readings = []
        for b in CFG.upkeep.dry_boxes:
            try:
                rh: float | None = float(await HA.state(b.entity) or "")
            except ValueError:
                rh = None
            readings.append((b.name, b.max_pct, rh))
        out["dry_boxes"] = upkeep.dry_boxes(readings)
    if SPOOLMAN:
        try:
            stock = await SPOOLMAN.spools()
            out["unpriced"] = spools.unpriced(stock)
            queued = JOBS.list(None, 500, upkeep.QUEUED)
            out["reorder"] = upkeep.reorder(stock, queued, CFG.upkeep.reorder_below_g)
            have: dict[str, float] = {}
            for sp in stock:
                if not sp.get("archived") and sp.get("material"):
                    have[sp["material"]] = have.get(sp["material"], 0.0) + float(
                        sp.get("remaining_g") or 0
                    )
            out["forecast"] = upkeep.forecast(
                JOBS.since(now - FORECAST_DAYS * 86400), have, FORECAST_DAYS
            )
            by_id = {s["id"]: s for s in stock}
            loaded = {
                n: by_id[int(sid)]
                for n in WATCHERS
                if (sid := JOBS.kv_get(f"active_spool:{n}")) and int(sid) in by_id
            }
            dried = {
                s["id"]: float(v)
                for s in loaded.values()
                if (v := JOBS.kv_get(f"dried:{s['id']}"))
            }
            out["drying"] = upkeep.drying(loaded, dried, CFG.upkeep.dry_after_days, now)
            if CFG.upkeep.weigh_every_days:
                out["weigh"] = spools.weigh_due(
                    loaded,
                    _weighed_at([s["id"] for s in loaded.values()]),
                    {s["id"]: t for s in loaded.values() if (t := _opened_at(s))},
                    CFG.upkeep.weigh_every_days,
                    now,
                )
        except httpx.HTTPError as e:
            out["spoolman_error"] = str(e) or type(e).__name__
    out["setup"] = setup_gaps.gaps(CFG, out["unpriced"], _cold_printers(now))
    return out


def _upkeep_tag(key: str) -> str:
    return "print_warden_upkeep_" + "".join(c if c.isalnum() else "_" for c in key)


async def upkeep_alerts(now: float | None = None) -> int:
    """Send each finding to the phone at most once a day, never in quiet hours. Returns how many were sent."""
    now = now or time.time()
    if not HA or (WATCHERS and await next(iter(WATCHERS.values())).quiet()):
        return 0
    report = await upkeep_report(now)
    items: list[tuple[str, str, str, list[tuple[str, ...]]]] = []
    for b in report.get("dry_boxes") or []:
        items.append(
            (
                f"drybox:{b['box']}",
                f"Dry box {b['box']}: {b['humidity'] if b['humidity'] is not None else '?'} %RH",
                f"Limit {b['max_pct']:g} %: {b['why']}.",
                [],
            )
        )
    for g in report.get("weigh") or []:
        items.append(
            (
                f"weigh:{g['spool_id']}",
                f"Weigh {g['code']} on {g['printer']}",
                (
                    f"{g['name']}: {'last weighed' if g['weighed'] else 'opened'} {g['days']:g} days ago. "
                    "Reply with what the scale reads, spool included (grams)."
                ),
                [(f"PRINT_WARDEN_WEIGH_{g['spool_id']}", "Enter grams", "textInput")],
            )
        )
    for r in report["reorder"]:
        items.append(
            (
                f"reorder:{r['material']}",
                f"{r['material']} is running low",
                (
                    f"{r['remaining_g']} g left across spools, {r['queued_g']} g queued: "
                    f"{r['after_queue_g']} g after the queue."
                ),
                [],
            )
        )
    for d in report["drying"]:
        items.append(
            (
                f"dry:{d['spool_id']}",
                f"Dry the {d['material']} on {d['printer']}",
                (
                    f"Spool {d['spool_id']} ({d['name'] or d['material']}) has been open "
                    f"{d['days_open']} days (dry every {d['dry_after_days']:g})."
                ),
                [(f"PRINT_WARDEN_DRIED_{d['spool_id']}", "Dried")],
            )
        )
    for m in report["maintenance"]:
        if m["due"]:
            items.append(
                (
                    f"maint:{m['printer']}:{m['item']}",
                    f"{m['printer']}: {m['item']} is due",
                    f"{m['hours']} h printed / {m['days']} days since it was last done.",
                    [(f"PRINT_WARDEN_MAINT_{m['printer']}:{m['item']}", "Done")],
                )
            )
    sent = 0
    for key, title, message, actions in items:
        last = float(JOBS.kv_get(f"upkeep_alerted:{key}") or 0)
        if now - last < UPKEEP_REPEAT_S:
            continue
        await HA.notify_actionable(title, message, actions, tag=_upkeep_tag(key))
        JOBS.kv_set(f"upkeep_alerted:{key}", str(now))
        sent += 1
    return sent


async def _health(printer: str, accept: bool = False) -> dict[str, Any]:
    w = _w(printer)
    inputs = await moonraker.health_inputs(w.p.moonraker)
    raw = JOBS.kv_get(f"health_snapshot:{printer}")
    taken = None
    if accept or raw is None:
        snap = phealth.snapshot(inputs["settings"], inputs["bed_mesh"])
        JOBS.kv_set(f"health_snapshot:{printer}", json.dumps(snap))
        taken = (
            "snapshot taken: later changes are compared with the printer as it is now"
        )
        raw = json.dumps(snap)
    found = phealth.findings(
        json.loads(raw),
        inputs["settings"],
        inputs["bed_mesh"],
        inputs["save_pending"],
        inputs["host"],
        inputs["mcus"],
        inputs["updates"],
    )
    JOBS.kv_set(f"health_findings:{printer}", json.dumps(found))
    return {
        "printer": printer,
        "findings": found,
        "note": taken,
        "klipper": inputs["host"],
        "mcus": inputs["mcus"],
    }


@mcp.tool()
async def printer_health(printer: str, accept: bool = False) -> dict[str, Any]:
    """Read-only health of one printer through Moonraker: Klipper settings changed since the known-good snapshot
    (every include resolved), a SAVE_CONFIG still pending, MCU firmware from a different Klipper release than the
    host, updates waiting, and saved bed meshes whose range grew. The first call takes the snapshot; `accept=True`
    takes a new one after a change you meant. Nothing on the printer is changed."""
    return await _health(printer, accept)


async def config_tick() -> dict[str, int]:
    """Hourly: each connected printer's Klipper config files are recorded (a restart records them too). Returns
    the number of changed files per printer."""
    out = {}
    for n, w in WATCHERS.items():
        if w.mr.connected:
            out[n] = len(await w.capture_config())
    return out


CONFIG_RECENT_S = 7 * 86400
"""How long a config change shows on the status page."""


def _local(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M")


def _version_row(printer: str, v: dict[str, Any]) -> dict[str, Any]:
    return {**v, "at_local": _local(v["at"])}


@mcp.tool()
async def config_history(
    printer: str, path: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """Read-only: the versions of a printer's Klipper config files the warden has recorded, newest first, with the
    lines each added and removed. `path` narrows to one file (as Moonraker names it, e.g. `printer.cfg`). The warden
    records the `*.cfg` files (not those in the printer's `config_ignore`) after every Klipper restart and hourly; pass a `version` to `config_diff` to see it."""
    ignore = _w(printer).p.config_ignore
    versions = CONFIGS.history(printer, path, max(1, min(limit, 200)), ignore)
    files = sorted(
        p
        for p, v in CONFIGS.latest(printer).items()
        if not v["gone"] and not confhist.ignored(p, ignore)
    )
    return {
        "printer": printer,
        "files": files,
        "versions": [_version_row(printer, v) for v in versions],
        "note": None
        if files
        else "nothing recorded yet: the first capture runs at the next Klipper restart or hourly pass",
    }


@mcp.tool()
async def config_diff(printer: str, version: int) -> dict[str, Any]:
    """Read-only: what one recorded config version changed, as a unified diff against the version before it (a
    file's first version shows in full). Versions come from `config_history`."""
    _w(printer)
    v = CONFIGS.get(printer, version)
    if not v:
        raise ValueError(f"no config version {version} for {printer}")
    prev = CONFIGS.previous(printer, v["path"], version)
    return {
        "printer": printer,
        "path": v["path"],
        "version": version,
        "at_local": _local(v["ts"]),
        "previous": prev["id"] if prev else None,
        "diff": confhist.diff(
            prev["content"] if prev else None,
            v["content"],
            v["path"],
            a=f"v{prev['id']}" if prev else "none",
            b=f"v{version}",
        ),
    }


async def todo_sync() -> list[str]:
    """Reorder findings as items on `upkeep.todo_entity` (a Home Assistant to-do list): added once, removed when
    the stock recovers. Returns the items on the list."""
    todo = CFG.upkeep.todo_entity
    if not (todo and HA and SPOOLMAN):
        return []
    want = {f"{r['material']} filament" for r in (await upkeep_report())["reorder"]}
    have = {k.split(":", 1)[1] for k in JOBS.kv_prefix("todo_added:")}
    for item in sorted(want - have):
        if await HA.call_service("todo", "add_item", {"entity_id": todo, "item": item}):
            JOBS.kv_set(f"todo_added:{item}", str(time.time()))
    for item in sorted(have - want):
        await HA.call_service("todo", "remove_item", {"entity_id": todo, "item": item})
        JOBS.kv_delete(f"todo_added:{item}")
    return sorted(want)


SCALE_STEP_G = 2.0


async def scale_tick() -> list[str]:
    """Each idle printer with a `spool_scale_entity` and an active spool: a scale reading that moved is a weigh-in.
    Not while printing: the printer shakes the scale. Returns the spools weighed."""
    if not (HA and SPOOLMAN):
        return []
    done = []
    for n, w in WATCHERS.items():
        sid = JOBS.kv_get(f"active_spool:{n}")
        if not (w.p.spool_scale_entity and sid) or w.status().get("state") in (
            "printing",
            "paused",
        ):
            continue
        try:
            gross = float(await HA.state(w.p.spool_scale_entity) or "")
        except ValueError:
            continue
        last = JOBS.kv_get(f"scale_last:{n}")
        if last is not None and abs(gross - float(last)) < SCALE_STEP_G:
            continue
        try:
            await weigh_spool(sid, gross, f"{n} spool scale")
        except (ValueError, httpx.HTTPError) as e:
            log.warning("scale %s: %s", n, e)
            continue
        JOBS.kv_set(f"scale_last:{n}", str(gross))
        done.append(spools.code(int(sid)))
    return done


async def health_alerts() -> None:
    """Hourly: each connected printer's health; an alert once per new set of findings."""
    for n, w in WATCHERS.items():
        if not w.mr.connected:
            continue
        try:
            found = (await _health(n))["findings"]
        except (httpx.HTTPError, KeyError, ValueError) as e:
            log.warning("health %s: %s", n, e)
            continue
        key = (
            hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()[:16]
            if found
            else ""
        )
        if key == (JOBS.kv_get(f"health_alerted:{n}") or ""):
            continue
        JOBS.kv_set(f"health_alerted:{n}", key)
        if found and HA:
            more = (
                f" (+{len(found) - 3} more: printer_health)" if len(found) > 3 else ""
            )
            await HA.alert(
                n,
                "warning",
                "printer health",
                "; ".join(f["detail"] for f in found[:3]) + more,
            )


async def presence_tick(now: float | None = None) -> str | None:
    """Read the presence entity once; on coming home, send the summary and offer what waited. Returns the change."""
    pr = CFG.presence
    if not (pr and HA):
        return None
    now = now or time.time()
    since = presence.STATE["away_since"]
    change = presence.update(
        presence.is_home(await HA.state(pr.entity), pr.home_states), now
    )
    if change == "back" and since:
        printers = {
            n: {
                "bed": BED.state(n)["state"],
                "queued": len(JOBS.queue(n)),
                "awaiting": bool(JOBS.list(n, 1, ("awaiting_approval",))),
            }
            for n in WATCHERS
        }
        msg = presence.summary(JOBS.since(since), printers, (now - since) / 3600)
        STORE.add(Event("warden", "welcome_home", "info", msg, alert=False))
        await HA.alert("warden", "info", "while you were out", msg)
        presence.STATE["away_since"] = None
        for n in WATCHERS:
            try:
                await advance_queue(n)
            except Exception:
                log.exception("welcome-home offer %s", n)
        if JOBS.kv_get("digest_pending") == "1":
            try:
                await digest_tick(now, force=True)
            except Exception:
                log.exception("held digest")
    return change


async def digest_tick(now: float | None = None, force: bool = False) -> str | None:
    """Send the weekly digest when its slot has passed since the last one ("sent"); while away, hold it for the
    return ("held"). The first pass after it is configured only starts the clock."""
    cfg = CFG.digest
    if not (cfg and HA):
        return None
    now = time.time() if now is None else now
    last = JOBS.kv_get("digest_sent")
    if last is None and not force:
        JOBS.kv_set("digest_sent", str(now))
        return None
    due_at = digest.slot(cfg.day, cfg.at, datetime.fromtimestamp(now).astimezone())
    if not force and float(last or 0) >= due_at.timestamp():
        return None
    if presence.away() and not force:
        JOBS.kv_set("digest_pending", "1")
        return "held"
    title, msg = digest.message(await _digest(now))
    await HA.alert("warden", "info", title, msg)
    STORE.add(Event("warden", "weekly_digest", "info", msg, alert=False))
    JOBS.kv_set("digest_sent", str(now))
    JOBS.kv_delete("digest_pending")
    return "sent"


async def _digest(now: float) -> dict[str, Any]:
    await _read_mains(60)
    down = {n: now - t for n in WATCHERS if (t := _down_since(n, now)) is not None}
    return digest.summary(
        JOBS.since(now - digest.WEEK_S), await upkeep_report(now), now, down
    )


@mcp.tool()
async def weekly_digest() -> dict[str, Any]:
    """The last seven days: prints done and failed (with the commonest reasons), hours, grams, kWh and cost, per
    printer and in all, and what is due (maintenance, drying, weigh-ins, reorders, materials running out). The same
    numbers as the weekly phone digest (`digest` in the config); read-only."""
    d = await _digest(time.time())
    d["message"] = digest.message(d)[1]
    return d


async def presence_loop() -> None:
    assert CFG.presence
    while True:
        try:
            await presence_tick()
        except Exception:
            log.exception("presence")
        await asyncio.sleep(CFG.presence.poll_s)


async def outcome_followups(now: float | None = None) -> int:
    """One more Good / Failed ask for a print left unlabelled (`outcome.due_followups`), never in quiet hours. Returns
    how many were sent."""
    now = time.time() if now is None else now
    if not HA or (WATCHERS and await next(iter(WATCHERS.values())).quiet()):
        return 0
    # since() goes by creation; due_followups picks by when the print ended
    jobs = JOBS.since(now - 14 * 86400)
    asked = {j["id"] for j in jobs if JOBS.kv_get(f"outcome_followup:{j['id']}")}
    sent = 0
    for j in outcome.due_followups(jobs, asked, now):
        when = datetime.fromtimestamp(j["finished_at"]).astimezone()
        url = f"{CFG.public_url}/history?outcome=unlabelled"
        await HA.notify_actionable(
            f"Still unlabelled: {j['name']}",
            f"{j['printer']}, {'finished' if j['state'] == 'done' else 'stopped'} {when:%a %H:%M}. "
            f"One tap keeps the failure stats honest; or label it at {url}",
            outcome.first(j["id"], j["state"] == "done"),
            tag=outcome.tag(j["id"]),
        )
        JOBS.kv_set(f"outcome_followup:{j['id']}", str(now))
        sent += 1
    return sent


async def queue_nudges(now: float | None = None) -> int:
    """`nudges`: the Bed cleared prompt again for a bed left occupied with a job waiting, one ask for a bed nobody has
    marked, and one Skip ask for a job queued a week. Never in quiet hours. Returns how many prompts were sent."""
    now = time.time() if now is None else now
    if not HA or (WATCHERS and await next(iter(WATCHERS.values())).quiet()):
        return 0
    sent = 0
    for n, w in WATCHERS.items():
        queued = JOBS.queue(n)
        bed = BED.state(n)
        last = JOBS.kv_get(f"bed_nudge:{n}")
        printing = w.status().get("state") in ("printing", "paused")
        if nudges.bed_reminder_due(
            bed, printing, len(queued), float(last) if last else None, now
        ):
            await HA.notify_actionable(
                f"{n}: is the bed clear?",
                f"The bed has been marked occupied for {nudges.ago(now - bed['since'])} and "
                f"{len(queued)} job(s) wait for it, next {queued[0]['name']}. Tap once it is empty.",
                [(f"PRINT_WARDEN_BEDCLEAR_{n}", "Bed cleared")],
                tag=f"print_warden_bed_{n}",
            )
            JOBS.kv_set(f"bed_nudge:{n}", str(now))
            sent += 1
        elif nudges.unknown_bed_ask_due(
            bed, printing, bool(JOBS.kv_get(f"bed_unknown_asked:{n}"))
        ):
            await HA.notify_actionable(
                f"{n}: is the bed clear?",
                f"Nobody has marked {n}'s bed clear or occupied yet, so it cannot auto-start and is never reminded "
                "about. Tap once it is empty; ignore this to leave it unknown.",
                [(f"PRINT_WARDEN_BEDCLEAR_{n}", "Bed cleared")],
                tag=f"print_warden_bed_{n}",
            )
            JOBS.kv_set(f"bed_unknown_asked:{n}", str(now))
            sent += 1
        asked = {j["id"] for j in queued if JOBS.kv_get(f"stale_asked:{j['id']}")}
        for j in nudges.stale_jobs(queued, asked, now):
            await HA.notify_actionable(
                f"Still want {j['name']}?",
                f"{n}: queued {nudges.ago(now - j['created'])} ago and not printed. Skip takes it off the queue "
                "(undo from the inbox); ignore this to keep it.",
                [(f"PRINT_WARDEN_SKIP_{j['id']}", "Skip")],
                tag=f"print_warden_stale_{j['id']}",
            )
            JOBS.kv_set(f"stale_asked:{j['id']}", str(now))
            sent += 1
    return sent


DOWN_LOOKBACK_S = 30 * 86400


PLUG_CONFIRM_S = 1800
"""A plug has to stay unreadable this long before it is raised: Moonraker reads `init` while it starts."""


async def _read_mains(max_age_s: float = 0) -> None:
    """Refresh every connected printer's power-device reading (`PrinterWatcher.mains`)."""

    async def one(w: PrinterWatcher) -> None:
        if w.status().get("moonraker_connected"):
            await w.read_mains(max_age_s)
        else:
            w.mains = None

    await asyncio.gather(*(one(w) for w in WATCHERS.values()))


def _powered_off(n: str) -> bool:
    """The printer's power device reads off, its Klipper is not ready and nothing is printing: idle, not down (a
    USB-powered board stays shut down until the next start powers the printer on)."""
    w = _w(n)
    active = JOBS.find_active(n)
    return (
        w.mains == "off"
        and w.status().get("klippy") != "ready"
        and not (active and active["state"] == "printing")
    )


async def _plug_nudge(n: str, now: float) -> int:
    """Raise a power device Moonraker cannot read, once per outage."""
    if _w(n).mains != "unreadable":
        if _w(
            n
        ).mains:  # read again; an unreachable Moonraker says nothing about the plug
            JOBS.kv_delete(f"plug_bad:{n}")
            JOBS.kv_delete(f"plug_told:{n}")
        return 0
    since = JOBS.kv_get(f"plug_bad:{n}")
    if not since:
        JOBS.kv_set(f"plug_bad:{n}", str(now))
        return 0
    if now - float(since) < PLUG_CONFIRM_S or JOBS.kv_get(f"plug_told:{n}"):
        return 0
    assert HA
    await HA.alert(
        n,
        "warning",
        f"{n}: can't read its power plug",
        f"Moonraker has no reading from power device {_w(n).p.power_device!r}, so the warden can't tell whether "
        "the printer is on and may not be able to power it on for a print. Check that the plug is online and its "
        "address in moonraker.conf, then restart Moonraker.",
    )
    JOBS.kv_set(f"plug_told:{n}", str(now))
    return 1


def _down_since(n: str, now: float) -> float | None:
    """When Klipper on `n` stopped being ready (None while it is ready or powered off): from the event log, else
    when the hourly pass first saw it down; not before the printer was last seen powered off."""
    if _powered_off(n):
        return None
    st = _w(n).status()
    if st.get("moonraker_connected") and st.get("klippy") == "ready":
        return None
    seen = JOBS.kv_get(f"down_seen:{n}")
    since = nudges.down_since(
        STORE.query(n, since=now - DOWN_LOOKBACK_S, limit=500)
    ) or (float(seen) if seen else None)
    off = JOBS.kv_get(f"off_seen:{n}")
    return max(since, float(off)) if since and off else since


def _restartable(n: str) -> bool:
    active = JOBS.find_active(n)
    st = _w(n).status()
    return rules.restart_helps(st.get("klippy"), st.get("klippy_message")) and not (
        active and active["state"] == "printing"
    )


def _shutdown_min_temp(n: str, now: float) -> float | None:
    """The heater's min_temp from what Klipper says now, else (after a failed restart) from its last shutdown."""
    low = rules.min_temp(_w(n).status().get("klippy_message") or "")
    if low is not None:
        return low
    for ev in STORE.query(n, since=now - DOWN_LOOKBACK_S, limit=500):
        if ev["kind"] == "klippy_shutdown":
            data = ev.get("data") or {}
            return rules.min_temp(data.get("state_message") or ev["message"])
    return None


async def down_nudges(now: float | None = None) -> int:
    """`nudges`: a printer whose Klipper has been down `DOWN_AFTER_S` is raised again daily, with Restart firmware
    when that is allowed; a cold-room shutdown whose `room_sensor` reads warm again is offered the restart once.
    Never in quiet hours. A printer that is powered off is not down, and one whose power device cannot be read gets
    one notice about the plug instead. Returns how many were sent."""
    now = time.time() if now is None else now
    if not HA:
        return 0
    quiet = bool(WATCHERS) and await next(iter(WATCHERS.values())).quiet()
    await _read_mains()
    sent = 0
    for n, w in WATCHERS.items():
        if not quiet:
            sent += await _plug_nudge(n, now)
        if _powered_off(n):
            JOBS.kv_set(f"off_seen:{n}", str(now))
            await HA.clear_notification(restart_tag(n))
        since = _down_since(n, now)
        if since is None:
            JOBS.kv_delete(f"down_seen:{n}")
            continue
        if not JOBS.kv_get(f"down_seen:{n}"):
            JOBS.kv_set(f"down_seen:{n}", str(since))
        if quiet or w.mains == "unreadable":
            continue
        st = w.status()
        sd = _last_shutdown(n, now)
        restart = _restartable(n)
        room = await w.room_c()
        actions = [(f"PRINT_WARDEN_RESTART_{n}", "Restart firmware")]
        low = _shutdown_min_temp(n, now)
        if (
            sd
            and sd["cause"] == "cold_room"
            and restart
            and nudges.warm_enough(room, low)
            and JOBS.kv_get(f"warm_asked:{n}") != str(since)
        ):
            await HA.notify_actionable(
                f"{n}: the room is warm now",
                f"The room reads {room:g} °C, {nudges.WARM_MARGIN_C:g} °C or more above the {low:g} °C min_temp; "
                f"Klipper has been shut down {nudges.ago(now - since)}. Restart it once the printer is safe.",
                actions,
                tag=restart_tag(n),
            )
            JOBS.kv_set(f"warm_asked:{n}", str(since))
            JOBS.kv_set(f"down_nudge:{n}", str(now))
            sent += 1
            continue
        last = JOBS.kv_get(f"down_nudge:{n}")
        if not nudges.down_reminder_due(since, float(last) if last else None, now):
            continue
        if sd:
            why = f"{sd['cause'].replace('_', ' ')}: {sd['hint']}."
        elif not st.get("moonraker_connected"):
            why = "Moonraker is unreachable."
        else:
            why = f"Klipper is {st.get('klippy') or 'not ready'}."
        if room is not None:
            why += f" Room {room:g} °C."
        title = f"{n}: Klipper down for {nudges.ago(now - since)}"
        if restart:
            await HA.notify_actionable(title, why, actions, tag=restart_tag(n))
        else:
            await HA.alert(n, "warning", title, why)
        JOBS.kv_set(f"down_nudge:{n}", str(now))
        sent += 1
    return sent


async def upkeep_loop(interval_s: float = 3600) -> None:
    """Hourly: upkeep alerts, and a fresh look at queues held for cheaper power (prices move by the hour)."""
    while True:
        try:
            await upkeep_alerts()
        except Exception:
            log.exception("upkeep")
        try:
            await health_alerts()
        except Exception:
            log.exception("health")
        for task in (
            todo_sync,
            scale_tick,
            digest_tick,
            outcome_followups,
            queue_nudges,
            down_nudges,
            version_tick,
            config_tick,
        ):
            try:
                await task()
            except Exception:
                log.exception(task.__name__)
        for n in WATCHERS:
            if JOBS.kv_get(f"power_hold:{n}") == "1":
                try:
                    await advance_queue(n)
                except Exception:
                    log.exception("power-hold re-offer %s", n)
        await asyncio.sleep(interval_s)


@mcp.tool()
async def upkeep_status() -> dict[str, Any]:
    """Filament and maintenance: materials whose Spoolman stock minus the queue is under upkeep.reorder_below_g,
    loaded spools due for drying (upkeep.dry_after_days), each printer's maintenance items with hours/days since
    they were last done and whether they are due, and `setup`: what is not configured yet, each with the line to add."""
    return await upkeep_report()


@mcp.tool()
def record_maintenance_done(printer: str, item: str, done_by: str) -> dict[str, Any]:
    """Record that a maintenance item (from the printer's `maintenance` config) was just done; its counter restarts.
    A record, not an action: nothing on the printer changes. `done_by` names who did it."""
    return record_maintenance(printer, item, done_by)


@mcp.tool()
def record_spool_dried(spool_id: int, done_by: str) -> dict[str, Any]:
    """Record that a spool was just dried; its drying reminder restarts. `done_by` names who did it."""
    return record_dried(spool_id, done_by)


def _entity_rows() -> dict[str, tuple[str, list[ha_entities.Row]]]:
    """printer -> (slug, its entity rows), for whichever transport publishes them."""
    now = datetime.now().astimezone()
    return {
        name: (
            ha_entities.slug(name),
            ha_entities.printer_entities(
                name,
                w.status(),
                JOBS.find_active(name),
                _print_left_s(name),
                len(JOBS.queue(name)),
                BED.state(name)["state"],
                JOBS.kv_get(f"loaded_material:{name}"),
                now,
                _maintenance(name),
            ),
        )
        for name, w in WATCHERS.items()
    }


async def publish_entities(force: bool = False) -> int:
    """Push each printer's HA entities; only what changed, plus everything every REPUBLISH_S (HA forgets REST-set
    states when it restarts). Returns how many were sent."""
    global _PUBLISHED_AT
    if not (HA and CFG.ha and CFG.ha.publish_entities and CFG.ha.token):
        return 0
    force = force or time.time() - _PUBLISHED_AT > REPUBLISH_S
    sent = 0
    for _slug, rows in _entity_rows().values():
        for entity, state, attrs in rows:
            if not force and _PUBLISHED.get(entity) == (state, attrs):
                continue
            if await HA.set_state(entity, state, attrs):
                _PUBLISHED[entity] = (state, attrs)
                sent += 1
    if force:
        _PUBLISHED_AT = time.time()
    return sent


async def entity_loop(interval_s: float = 30) -> None:
    """MQTT discovery when home_assistant.mqtt is set, otherwise the REST states API."""
    if CFG.ha and CFG.ha.publish_entities and CFG.ha.mqtt:
        await mqtt_entities.MqttEntities(CFG.ha.mqtt, __version__).run(
            _entity_rows, interval_s
        )
        return
    while True:
        try:
            await publish_entities()
        except Exception:
            log.exception("publish entities")
        await asyncio.sleep(interval_s)


class TokenAuth:
    """Bearer token (or ?token=, for clients that can only set a URL) on everything but the open paths. The pages a
    person uses also take the operator's sign-in cookie, and send a browser without either to `/signin`. `/inbox`
    and sign-in check the operator themselves: the token alone never answers a prompt."""

    OPEN = (
        "/",
        "/healthz",
        "/obico/webhook",
        "/ha/action",
        "/inbox",
        "/queue",
        "/ntfy/tap",
        "/signin",
        "/signout",
    )
    PAGES = ("/status", "/stage", "/spools", "/health", "/history", "/signoff")

    def __init__(self, app: ASGIApp, token: str | None, password: str | None = None):
        self.app = app
        self.token = (token or "").encode()
        self.password = password

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.token or self._open(scope["path"]):
            await self.app(scope, receive, send)
            return
        req = Request(scope)
        auth = req.headers.get("authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else ""
        given = given or req.query_params.get("token", "")
        if hmac.compare_digest(given.encode(), self.token):
            await self.app(scope, receive, send)
            return
        page = any(
            scope["path"] == p or scope["path"].startswith(p + "/") for p in self.PAGES
        )
        if page and signin.cookie_ok(req.cookies.get(signin.COOKIE), self.password):
            await self.app(scope, receive, send)
            return
        if page and self.password and req.method == "GET":
            await RedirectResponse(f"/signin?next={scope['path']}", status_code=303)(
                scope, receive, send
            )
            return
        await JSONResponse({"error": "unauthorized"}, status_code=401)(
            scope, receive, send
        )

    def _open(self, path: str) -> bool:
        # An upload link carries its own one-time secret; /upload itself keeps needing the token.
        return path in self.OPEN or path.startswith(("/files/", "/upload/"))


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    for what, ok in (
        (
            "PRINT_WARDEN_TOKEN unset: /mcp and /upload are open to the network",
            CFG.api_token,
        ),
        (
            "OBICO_WEBHOOK_SECRET unset: /obico/webhook is disabled",
            CFG.obico_webhook_secret,
        ),
        (
            "HA_ACTION_SECRET unset: /ha/action is disabled",
            CFG.ha and CFG.ha.action_secret,
        ),
    ):
        if not ok:
            log.warning(what)
    with contextlib.suppress(OSError, ValueError):
        for key in config.unknown_in(
            os.environ.get("PRINT_WARDEN_CONFIG", "printers.yaml")
        ):
            log.warning("config: unknown key %s is ignored", key)
    tasks = [
        asyncio.create_task(w.run(), name=f"watch:{n}") for n, w in WATCHERS.items()
    ]
    tasks.append(asyncio.create_task(housekeeping(), name="housekeeping"))
    tasks.append(asyncio.create_task(entity_loop(), name="ha-entities"))
    tasks.append(asyncio.create_task(upkeep_loop(), name="upkeep"))
    if CFG.presence and HA:
        tasks.append(asyncio.create_task(presence_loop(), name="presence"))
    if CFG.ha and CFG.ha.token:
        tasks.append(
            asyncio.create_task(
                watch_notification_actions(CFG.ha, _on_ha_action), name="ha-events"
            )
        )
    async with mcp.session_manager.run():
        yield
    for t in tasks:
        t.cancel()
    if HA:
        await HA.aclose()


for _d in PUBLIC_DIRS:
    (CFG.storage_dir / _d).mkdir(parents=True, exist_ok=True)
# Only these subtrees are served: the databases and uploaded models never are. /files stays tokenless because the
# phone fetches notification images by URL.
app = Starlette(
    routes=[
        Route("/", home),
        Route("/healthz", health),
        Route("/status", status_page),
        Route("/health", health_page),
        Route("/history", history_page, methods=["GET", "POST"]),
        Route("/signoff", signoff_page, methods=["GET", "POST"]),
        Route("/signoff/report", signoff_report),
        Route("/inbox", inbox_page, methods=["GET", "POST"]),
        Route("/queue", queue_page, methods=["POST"]),
        Route("/ntfy/tap", ntfy_tap, methods=["POST"]),
        Route("/signin", signin_page, methods=["GET", "POST"]),
        Route("/signout", signout, methods=["POST"]),
        Route("/status/bed/{printer}", bed_clear_page, methods=["POST"]),
        Route("/stage", stage_page, methods=["GET", "POST"]),
        Route("/spools", spools_page),
        Route("/spools/{action}", spools_page, methods=["POST"]),
        Route("/stage/queue", stage_queue, methods=["POST"]),
        Route("/stage/discard", stage_discard, methods=["POST"]),
        Route("/obico/webhook", obico_webhook, methods=["POST"]),
        Route("/upload", upload, methods=["POST"]),
        Route("/upload/{key}", upload_link, methods=["PUT"]),
        Route("/ha/action", ha_action, methods=["POST"]),
        *(
            Mount(f"/files/{d}", app=StaticFiles(directory=str(CFG.storage_dir / d)))
            for d in PUBLIC_DIRS
        ),
        Mount("/", app=mcp.streamable_http_app()),
    ],
    lifespan=lifespan,
)
install_tool_gate(mcp)
asgi: ASGIApp = TokenAuth(app, CFG.api_token, CFG.operator_password)
if CFG.oauth:
    _checker = TokenChecker(CFG.oauth)
    _login = None
    if CFG.oauth.pages:
        _parts = urlsplit(CFG.oauth.resource)
        _login = BrowserLogin(
            CFG.oauth,
            _checker,
            ntfy.secret(JOBS, "remote_secret"),
            f"{_parts.scheme}://{_parts.netloc}",
        )
    asgi = RemoteGate(asgi, app, CFG.oauth, _checker, _login)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    uvicorn.run(asgi, host=CFG.host, port=CFG.port, log_level="warning")
