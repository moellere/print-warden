"""Per-printer orchestration: Moonraker updates -> rules -> events, snapshots, alerts, light, timelapse, job
tracking, spool usage, and job reconciliation whenever the Moonraker connection (re)starts."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from . import (
    bedcheck,
    calibration,
    cameras,
    config_history,
    energy,
    failures,
    footprint,
    moonraker,
    nudges,
    outcome,
    park,
    phase,
    policy,
    presence,
    reconcile,
    timelapse,
)
from .bedcheck import BedStore, Check
from .config import Config, Printer
from .events import Event, EventStore
from .ha import HAClient
from .jobs import JobStore
from .moonraker import MoonrakerClient
from .rules import RuleEngine, took, with_mains_off
from .spoolman import Spoolman
from .upkeep_checks import clock_skew

log = logging.getLogger(__name__)
FINAL_KINDS = ("print_complete", "print_cancelled", "print_error")
COOL_SCALE = 1.0
"""Scales the cooling grace; the demo runs it faster."""
COOL_RETRY_S = 30.0
COOL_CONFIRM_S = 10
COOL_REALERT_S = 600.0
COOL_GIVE_UP_S = 3600.0
"""How long an unreachable printer, or a warden that was off, still gets its heaters switched off on return."""
SHUTDOWN_AFTER_S = 5.0
"""A shutdown this soon after a print was cancelled is what ended it."""
RECOUNT_AFTER_S = 120.0
RECOUNT_S = 30 * 86400.0
PAUSE_POLL_S = 30.0
SPOOL_POLL_S = 60.0
MAINS_READ_S = 5.0
BED_SETTLE_S = 30.0


def _hm(seconds: float) -> str:
    m = round(seconds / 60)
    return f"{m // 60}h {m % 60:02d}m"


def used_grams(job: dict[str, Any], used_mm: float | None) -> float | None:
    """Grams actually extruded, scaled from the slicer's estimate by the length Klipper reports."""
    est_g, est_m = job.get("filament_g"), job.get("filament_m")
    if used_mm is not None and est_g and est_m:
        return float(est_g) * used_mm / (float(est_m) * 1000)
    return None


def completion_summary(
    job: dict[str, Any], duration_s: float, used_mm: float | None
) -> str:
    parts = [f"{job['name']} done in {_hm(duration_s)}"]
    est = job.get("est_seconds")
    if est and duration_s:
        parts.append(f"est {_hm(est)} ({duration_s / est - 1:+.0%})")
    grams = used_grams(job, used_mm)
    if grams is not None:
        parts.append(f"{grams:.0f} g")
    return ", ".join(parts)


DISCONNECT_GRACE_S = 60.0
"""How long an idle printer's Klipper may stay disconnected before it alerts."""
OBICO_ECHOES = {
    "obico_printcancelled": ("print_cancelled", "print_error", "klippy_shutdown", "print_cancel_requested"),
    "obico_printpaused": ("print_paused",),
}  # fmt: skip
"""Obico's end-of-print and pause notices, and the warden's own events that already told the operator the same."""
ECHO_WAIT_S = 5.0
"""How long an Obico notice waits for the warden's own event about the same print (they arrive in either order)."""
ECHO_WINDOW_S = 120.0


def restart_tag(printer: str) -> str:
    """The notification tag of a printer's Restart firmware prompt."""
    return f"print_warden_restart_{printer}"


class PrinterWatcher:
    def __init__(
        self,
        cfg: Config,
        printer: Printer,
        store: EventStore,
        ha: HAClient | None,
        jobs: JobStore | None = None,
        spoolman: Spoolman | None = None,
        bed: BedStore | None = None,
        configs: config_history.ConfigStore | None = None,
    ):
        self.configs = configs
        self.jobs = jobs
        self.spoolman = spoolman
        self.bed = bed
        self.check_skipped: str | None = None
        self.rehomed_z: float | None = None
        self.start_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self.cfg = cfg
        self.p = printer
        self.store = store
        self.ha = ha
        self.rules = RuleEngine(printer.name, printer.rules)
        self.mr = MoonrakerClient(printer.ws_url, self._on_update, printer.moonraker)
        self.light_prior: str | None = None
        self.job_dir: Path | None = None
        self.snap_failed = 0
        """Layer snapshots that failed during the current print."""
        self.klippy_ready_at = 0.0
        """When Klipper last reported ready (a disconnect followed by this within the grace is a restart)."""
        self.mains: str | None = None
        """What the power device last read (see `read_mains`)."""
        self.mains_at = 0.0
        self.last_alert: dict[str, float] = {}
        self.last_update = 0.0
        self.meter = (
            energy.Meter(jobs, self._read_power)
            if printer.power_entity and ha and jobs
            else None
        )
        self._metering: str | None = None
        self._pause_watch: str | None = None
        self._spool_at = 0.0
        self._cooling = False
        self._spool_lock = asyncio.Lock()
        """Held while a print's filament comes off a spool, so a swap and the end of the print cannot both take it."""

    async def run(self) -> None:
        await self.mr.run()

    async def _on_update(self, state: dict[str, Any], signal: str | None) -> None:
        self.last_update = time.time()
        for ev in self.rules.evaluate(state, signal):
            try:
                if (
                    ev.kind == "klippy_shutdown"
                    and self.p.power_device
                    and await self._mains_off()
                ):
                    with_mains_off(ev)
                await self.handle(ev)
            except Exception:
                # one event that could not be handled is logged; the ones after it, and the watch, go on
                log.exception("%s: handling %s", self.p.name, ev.kind)
        if signal == "snapshot":
            await self.reconcile_jobs()
            await self.recount_jobs()
            self._resume_cooling()
        self._watch_pause()
        self._watch_spool()

    def _watch_spool(self) -> None:
        """While printing, look at what is left on the spool once a minute."""
        if (
            self.spoolman
            and self.jobs
            and self.ha
            and self.cfg.upkeep.low_spool_g > 0
            and self.mr.state.get("print_stats", {}).get("state") == "printing"
            and time.time() - self._spool_at >= SPOOL_POLL_S
        ):
            self._spool_at = time.time()
            self._spawn(self._spool_low())

    async def _spool_low(self) -> None:
        """One alert per print, with a Pause button, once the loaded spool is down to `upkeep.low_spool_g` by count.
        A runout sensor cannot see the end of a spool whose filament is tied to it: the filament stops moving but
        never leaves the sensor. Held through quiet hours."""
        assert self.spoolman and self.jobs and self.ha
        job = self.jobs.find_active(self.p.name)
        ps = self.mr.state.get("print_stats", {})
        if (
            not job
            or not job.get("spool_id")
            or ps.get("filename") != job["remote_name"]
        ):
            return
        sid = int(job["spool_id"])
        key = f"spool_low:{job['id']}:{sid}"
        # the spool was unloaded during the print
        if self.jobs.kv_get(f"active_spool:{self.p.name}") != str(sid):
            return
        if self.jobs.kv_get(key) or await self.quiet():
            return
        total = float(ps.get("filament_used") or 0)
        used = used_grams(job, max(0.0, total - self._taken(job["id"])["mm"]))
        try:
            spool = await self.spoolman.spool(sid)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            log.warning("%s spool %s: %s", self.p.name, sid, e)
            return
        # Spoolman is only told at the end of a print (or a swap), so this print's use is still to come off
        if used is None or spool.get("remaining_g") is None:
            return
        left = max(0.0, float(spool["remaining_g"]) - used)
        if left > self.cfg.upkeep.low_spool_g:
            return
        need = max(0.0, float(job["filament_g"]) - (used_grams(job, total) or 0))
        self.jobs.kv_set(key, str(time.time()))
        msg = (
            f"About {left:.0f} g left on {spool['code']} by count; {job['name']} needs {need:.0f} g more. If the end is "
            "tied to the spool, the runout sensor will not notice."
        )
        self.store.add(
            Event(
                self.p.name,
                "spool_low",
                "warning",
                msg,
                {"spool_id": sid, "left_g": round(left, 1), "need_g": round(need, 1)},
                alert=False,
            )
        )
        await self.ha.notify_actionable(
            f"{self.p.name}: spool nearly empty",
            msg,
            [(f"PRINT_WARDEN_PAUSE_{job['id']}", "Pause print")],
            tag=f"print_warden_spool_{job['id']}",
        )

    async def _mains_off(self) -> bool:
        """The power device reads off. A failed read counts as on, so a real fault still alerts."""
        return await self.read_mains() == "off"

    async def read_mains(self, max_age_s: float = 0) -> str | None:
        """The printer's power device: `on`, `off`, `unreadable` (Moonraker answers but has no reading: `init`,
        `error`, no such device), or None (no device configured, or Moonraker itself does not answer)."""
        if not self.p.power_device:
            return None
        if time.time() - self.mains_at < max_age_s:
            return self.mains
        try:
            state = await asyncio.wait_for(
                moonraker.power(self.p.moonraker, self.p.power_device), MAINS_READ_S
            )
            self.mains = state if state in ("on", "off") else "unreadable"
        except httpx.HTTPStatusError:
            self.mains = "unreadable"
        except (httpx.HTTPError, TimeoutError, ValueError):
            self.mains = None
        self.mains_at = time.time()
        return self.mains

    def _spawn(self, coro: Any) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._done)

    def _done(self, t: asyncio.Task[Any]) -> None:
        """A background task's failure is logged, not left for the garbage collector to mention."""
        self._tasks.discard(t)
        if not t.cancelled() and (e := t.exception()) is not None:
            log.error("%s: %s failed", self.p.name, t.get_coro(), exc_info=e)

    async def handle(self, ev: Event, snapshot_camera: str | None = None) -> None:
        if ev.kind in OBICO_ECHOES and ev.alert and "echo_of" not in ev.data:
            self._spawn(self._obico_echo(ev, snapshot_camera))
            return
        cam = snapshot_camera or (
            "bed" if "bed" in self.p.cameras else next(iter(self.p.cameras), None)
        )
        if ev.kind == "print_started":
            if self.bed:
                self.bed.set_state(
                    self.p.name, "occupied", f"printing {ev.data.get('filename') or ''}"
                )
            await self._light(True)
            self.snap_failed = 0
            self.job_dir = (
                self.cfg.storage_dir
                / "timelapse"
                / self.p.name
                / time.strftime("%Y%m%d-%H%M%S")
            )
        if (
            ev.kind == "layer_changed"
            and self.p.rules.layer_snapshot
            and self.job_dir
            and cam
        ):
            await self._snap(cam, self.job_dir, f"L{ev.data.get('layer', 0):05d}")
        if (
            ev.kind == "klippy_shutdown"
            and ev.data.get("cause") == "cold_room"
            and (room := await self.room_c()) is not None
        ):
            ev.data["room_c"] = room
            ev.message += f" Room {room:g} °C."
        if ev.kind == "print_error" and (changed := self._config_changed()):
            ev.data["config_changed"] = changed
            ev.message += f"; Klipper config changed since the last good print: {', '.join(changed)}"
        if ev.kind == "print_paused" and (at := self._cancel_at()):
            ev.message += f"; cancels itself at {at} unless resumed"
        if ev.alert and cam:
            path = await self._snap(cam, None, None)
            if path:
                ev.snapshot = str(path.relative_to(self.cfg.storage_dir))
        try:
            job = self._track_job(ev)
        except ValueError as e:
            log.warning("%s job tracking: %s", self.p.name, e)
            job = None
        if ev.kind == "klippy_shutdown" and job is None:
            self._blame_shutdown(ev)
        if ev.kind == "print_started" and self.jobs:
            self.jobs.kv_delete(f"spool_taken:{self._outside}")
        elif ev.kind == "print_paused":
            self._note_pause()
        if self.meter:
            self._meter_event(ev, job)
        frames = self.job_dir
        deferred = False
        shutdown = ev.kind == "klippy_shutdown" and job is not None
        if ev.kind in FINAL_KINDS or shutdown:
            await self._light(False)
            self.job_dir = None
            if self.bed:
                self.bed.set_state(self.p.name, "occupied", ev.kind)
                self._spawn(self._after_print(job, ev.kind))
            if ev.kind != "print_complete" and not shutdown:
                self._spawn(self._cool_after_failure(ev.kind))
            used = ev.data.get("filament_used_mm")
            if job:
                self._spawn(self._outcome_prompt(job, ev, cam))
            if job:
                await self.settle_spool(job, used, ev.data.get("print_duration"))
                if ev.kind == "print_complete":
                    ev.message = completion_summary(
                        job, ev.data.get("print_duration") or 0, used
                    )
            shots = bool(frames and any(frames.glob("*.jpg")))
            expected = bool(
                job and job.get("layers") and self.p.rules.layer_snapshot and cam
            )
            if frames and (shots or expected):
                deferred = ev.alert and ev.kind == "print_complete"
                self._spawn(
                    self._finish_timelapse(
                        frames, job, ev if deferred else None, self.snap_failed
                    )
                )
        if job is None and ev.data.get("filament_used_mm"):
            await self._settle_outside(ev)
        # an idle printer's shutdown (no print settled by it): the alert carries a Restart firmware button instead
        restart = (
            ev.kind == "klippy_shutdown"
            and ev.alert
            and job is None
            and self.ha is not None
        )
        self.store.add(ev)
        if ev.alert and not deferred and not restart:
            await self._alert(ev)
        if restart:
            self._spawn(self._restart_prompt(ev))
        elif ev.kind == "klippy_ready" and self.ha:
            self._spawn(self.ha.clear_notification(restart_tag(self.p.name)))
        if ev.kind == "klippy_ready":
            self.klippy_ready_at = time.time()
            if self.configs:  # a config edit takes effect at a restart: see what it was
                self._spawn(self.capture_config())
        elif ev.kind == "klippy_disconnected" and not ev.alert:
            self._spawn(self._disconnect_watch(time.time()))
        if ev.kind == "first_layer_check":
            self._spawn(self._first_layer_prompt(ev))
        elif ev.kind == "obico_failure" and (
            (ev.data.get("obico") or {}).get("event") or {}
        ).get("print_paused"):
            self._spawn(self._pause_prompt(ev))

    def _cancel_at(self, since: float | None = None) -> str | None:
        """When a print paused at `since` (default now) cancels itself, as a local 12-hour time, or None when off."""
        mins = self.cfg.paused_cancel_minutes
        if mins <= 0:
            return None
        at = datetime.fromtimestamp((since or time.time()) + mins * 60).astimezone()
        return at.strftime("%I:%M %p").lstrip("0")

    def _watch_pause(self) -> None:
        """A paused print gets a deadline; started from telemetry, so it also resumes after a warden restart."""
        if not self.jobs or self.cfg.paused_cancel_minutes <= 0:
            return
        if self.mr.state.get("print_stats", {}).get("state") != "paused":
            return
        job = self.jobs.find_active(self.p.name)
        if job and self._pause_watch != job["id"]:
            self._pause_watch = job["id"]
            self._spawn(self._pause_deadline(job["id"]))

    async def _pause_deadline(self, job_id: str) -> None:
        """Cancel the print, heaters off, once it has been paused `paused_cancel_minutes` with nobody answering. A
        resume, a cancel or another file on the printer ends the watch; the pause start survives a restart."""
        assert self.jobs
        key = f"paused_since:{job_id}"
        since = float(self.jobs.kv_get(key) or 0) or time.time()
        self.jobs.kv_set(key, str(since))
        deadline = since + self.cfg.paused_cancel_minutes * 60
        try:
            while True:
                job = self.jobs.get(job_id)
                st = self.status()
                if (
                    job["state"] != "printing"
                    or st.get("state") != "paused"
                    or st.get("filename") != job["remote_name"]
                ):
                    self.jobs.kv_delete(key)
                    return
                left = deadline - time.time()
                if left <= 0:
                    break
                await asyncio.sleep(min(PAUSE_POLL_S, left))
            await self._auto_cancel(job)
            self.jobs.kv_delete(key)
        finally:
            if self._pause_watch == job_id:
                self._pause_watch = None

    async def _auto_cancel(self, job: dict[str, Any]) -> None:
        assert self.jobs
        mins = self.cfg.paused_cancel_minutes
        try:
            await moonraker.cancel_print(self.p.moonraker)
        except httpx.HTTPError as e:
            self.jobs.note(
                job["id"],
                f"cancel after {mins:g} min paused failed: {moonraker.why(e)}",
            )
            ev = Event(
                self.p.name,
                "print_auto_cancel_failed",
                "critical",
                f"{job['name']} has been paused {mins:g} min; cancelling it or switching the heaters off failed ({moonraker.why(e)})",
                {"job_id": job["id"]},
                alert=True,
            )
        else:
            self.jobs.note(
                job["id"],
                f"cancelled after {mins:g} min paused with no answer; heaters off",
            )
            ev = Event(
                self.p.name,
                "print_auto_cancelled",
                "warning",
                f"Cancelled {job['name']}: paused {mins:g} min with no answer. Heaters off.",
                {"job_id": job["id"]},
                alert=True,
            )
            if self.ha:
                await self.ha.clear_notification(f"print_warden_pause_{job['id']}")
        self.store.add(ev)
        await self._alert(ev)

    async def _cool_after_failure(self, kind: str, waited_s: float = 0) -> None:
        """A cancelled or failed print leaves the heaters on unless the printer's own macro switched them off. After
        the printer's grace (`cool_after_error_s` / `cool_after_cancel_s`), an idle printer still heating gets
        TURN_OFF_HEATERS, again every `COOL_RETRY_S` until its targets read 0. Survives a warden restart."""
        if self._cooling:
            return
        self._cooling = True
        key = f"cooling:{self.p.name}"
        try:
            if self.jobs:
                self.jobs.kv_set(
                    key, json.dumps({"kind": kind, "at": time.time() - waited_s})
                )
            await self._cool(kind, waited_s)
            if self.jobs:
                self.jobs.kv_delete(key)
        finally:
            self._cooling = False

    def _resume_cooling(self) -> None:
        """Pick up a cool-down the warden was restarted in the middle of."""
        if self._cooling or not self.jobs:
            return
        key = f"cooling:{self.p.name}"
        if not (raw := self.jobs.kv_get(key)):
            return
        left = json.loads(raw)
        waited = time.time() - float(left["at"])
        if waited > COOL_GIVE_UP_S:
            self.jobs.kv_delete(key)
        else:
            self._spawn(self._cool_after_failure(left["kind"], waited))

    def _hot(self) -> list[str]:
        st = self.status()
        return [n for n in ("extruder", "bed") if float(st[n].get("target") or 0) > 0]

    async def _cool(self, kind: str, waited_s: float) -> None:
        grace = (
            self.p.cool_after_error_s
            if kind == "print_error"
            else self.p.cool_after_cancel_s
        )
        why = "was cancelled" if kind == "print_cancelled" else "stopped with an error"
        await asyncio.sleep(max(0.0, grace - waited_s) * COOL_SCALE)
        began, tries, alerted_at, was_hot = time.time(), 0, 0.0, ""
        while True:
            st = self.status()
            if st.get("state") in ("printing", "paused"):
                return
            klippy = st.get("klippy")
            if self.start_lock.locked():
                pass  # a start is being tried: it prints, which ends this, or it is refused and this goes on
            elif not self.mr.connected or klippy is None:
                # nothing can be read or sent; a lost connection has its own alert
                if time.time() - began > COOL_GIVE_UP_S:
                    return
            elif klippy != "ready":
                return  # a shut down or restarting Klipper has its heaters off
            elif not (hot := self._hot()):
                break
            else:
                tries += 1
                was_hot = " and ".join(hot)
                failed = None
                try:
                    await moonraker.heaters_off(self.p.moonraker)
                except httpx.HTTPError as e:
                    failed = moonraker.why(e)
                if await self._targets_zero():
                    continue
                if not failed:
                    failed = "Klipper took the command but the target has not changed"
                log.warning("%s heaters off, try %d: %s", self.p.name, tries, failed)
                if time.time() - alerted_at >= COOL_REALERT_S:
                    again = f" (try {tries})" if tries > 1 else ""
                    alerted_at = time.time()
                    ev = Event(
                        self.p.name,
                        "heaters_left_on",
                        "critical",
                        f"Still heating after the print {why}: {was_hot}. Switching off failed{again}: {failed}. Trying "
                        f"again every {COOL_RETRY_S:g} s; switch it off at the printer if you can.",
                        {"tries": tries, "why": failed},
                        alert=True,
                    )
                    self.store.add(ev)
                    await self._alert(ev)
            await asyncio.sleep(COOL_RETRY_S * COOL_SCALE)
        if not tries:
            self._cooled(kind, "the printer")
            return
        self._cooled(kind, "the warden")
        if alerted_at:
            msg = f"The heaters are off now, after {tries} {'try' if tries == 1 else 'tries'}."
        else:
            msg = f"Heaters off: the {was_hot} still heated {grace:g} s after the print {why}."
        ev = Event(self.p.name, "heaters_off_after_failure", "warning", msg, alert=True)
        self.store.add(ev)
        # the all-clear for a critical alert goes out in quiet hours too
        await self._alert(ev, always=bool(alerted_at))

    async def _targets_zero(self) -> bool:
        """Whether the heater targets read 0 within `COOL_CONFIRM_S` of the command."""
        for _ in range(COOL_CONFIRM_S):
            if not self._hot():
                return True
            await asyncio.sleep(COOL_SCALE)
        return not self._hot()

    def _cooled(self, kind: str, by: str) -> None:
        if self.jobs:
            self.jobs.kv_set(
                f"cooled_by:{self.p.name}",
                json.dumps({"by": by, "kind": kind, "at": time.time()}),
            )

    async def _read_power(self) -> dict[str, Any] | None:
        assert self.ha and self.p.power_entity
        return await self.ha.state_full(self.p.power_entity)

    async def _price(self) -> float | None:
        e = self.cfg.energy
        if e.price_per_kwh is not None:
            return e.price_per_kwh
        if e.price_entity and self.ha:
            try:
                return float(await self.ha.state(e.price_entity) or "")
            except ValueError:
                return None
        return None

    def _meter_event(self, ev: Event, job: dict[str, Any] | None) -> None:
        """Start metering a tracked print, mark its first layer, and settle it at the end."""
        if ev.kind == "print_started" and job:
            self._spawn(self._meter_job(job["id"], start=True))
        elif ev.kind == "layer_changed" and self.jobs:
            active = self.jobs.find_active(self.p.name)
            if active:
                assert self.meter
                self._spawn(self.meter.first_layer(active["id"]))
                if self._metering != active["id"]:
                    # the warden restarted mid-print: carry on sampling what was started
                    self._spawn(self._meter_job(active["id"], start=False))
        elif ev.kind in FINAL_KINDS and job:
            self._spawn(self._meter_stop(job["id"]))

    async def _meter_job(self, job_id: str, start: bool) -> None:
        assert self.meter and self.jobs
        if start:
            await self.meter.start(job_id, await self._price())
        if self.jobs.kv_get(f"energy:{job_id}") is None:
            return
        self._metering = job_id
        try:
            while self.jobs.get(job_id)["state"] == "printing":
                await asyncio.sleep(energy.SAMPLE_S)
                await self.meter.sample(job_id)
        finally:
            if self._metering == job_id:
                self._metering = None

    async def _meter_stop(self, job_id: str) -> None:
        assert self.meter and self.jobs
        fields = await self.meter.stop(job_id, await self._price())
        if fields:
            self.jobs.note(job_id, f"used {fields['energy_kwh']:.2f} kWh", **fields)

    def _track_job(self, ev: Event) -> dict[str, Any] | None:
        if not self.jobs:
            return None
        fn = (ev.data.get("filename") or "").split("/")[-1]
        if ev.kind == "print_started":
            for j in self.jobs.list(
                self.p.name, 5, ("approved", "staged", "awaiting_approval")
            ):
                if (j["remote_name"] or "").split("/")[-1] == fn:
                    return self.jobs.transition(
                        j["id"],
                        "printing",
                        "print_started seen",
                        started_at=time.time(),
                    )
        elif ev.kind == "klippy_shutdown":
            # A shutdown ends the print for good: settle the job now rather than when Klipper restarts.
            active = self.jobs.find_active(self.p.name)
            if active and active["state"] == "printing":
                return self.jobs.transition(
                    active["id"],
                    "failed",
                    ev.kind,
                    finished_at=time.time(),
                    error=ev.message,
                    failure_cause=ev.data.get("cause") or "unknown",
                    failure_detail=str(ev.data.get("state_message") or "")[:400],
                )
        elif ev.kind in FINAL_KINDS:
            active = self.jobs.find_active(self.p.name)
            if active and (
                not fn or (active["remote_name"] or "").split("/")[-1] == fn
            ):
                state = "done" if ev.kind == "print_complete" else "failed"
                return self.jobs.transition(
                    active["id"],
                    state,
                    ev.kind,
                    finished_at=time.time(),
                    error=ev.message if state == "failed" else None,
                )
        return None

    def _blame_shutdown(self, ev: Event) -> None:
        """A stop button on a printer that resets its file ends the print as a cancel, and the shutdown follows within
        a second: that job's cause is the shutdown, not an operator's cancel."""
        if not self.jobs:
            return
        for j in self.jobs.list(self.p.name, 5, ("failed",)):
            ago = ev.ts - float(j.get("finished_at") or 0)
            if 0 <= ago <= SHUTDOWN_AFTER_S and not j.get("failure_cause"):
                self._blame(j, ev.data)
                return

    def _blame(self, job: dict[str, Any], data: dict[str, Any]) -> None:
        assert self.jobs
        cause = str(data.get("cause") or "unknown")
        self.jobs.note(
            job["id"],
            f"ended by a Klipper shutdown ({cause.replace('_', ' ')})",
            failure_cause=cause,
            failure_detail=str(data.get("state_message") or "")[:400],
        )

    @property
    def _outside(self) -> str:
        """Stands in for the job id while the printer runs a print the warden did not stage."""
        return f"outside:{self.p.name}"

    def _taken(self, ref: str) -> dict[str, Any]:
        """What the running print (a job id, or `_outside`) has already had deducted: mm, its cost (None once any part
        had no price), and `paused_mm`, the filament used at its last pause."""
        raw = self.jobs.kv_get(f"spool_taken:{ref}") if self.jobs else None
        return json.loads(raw) if raw else {"mm": 0.0, "cost": 0.0, "paused_mm": None}

    def _keep_taken(self, ref: str, taken: dict[str, Any]) -> None:
        assert self.jobs
        self.jobs.kv_set(f"spool_taken:{ref}", json.dumps(taken))

    def _running(self) -> tuple[str, dict[str, Any] | None, float] | None:
        """The print on the printer now: its `_taken` reference, its job (None when started outside), mm used."""
        ps = self.mr.state.get("print_stats", {})
        if not self.jobs or ps.get("state") not in ("printing", "paused"):
            return None
        used = float(ps.get("filament_used") or 0)
        job = self.jobs.find_active(self.p.name)
        if job and job["remote_name"] == ps.get("filename"):
            return job["id"], job, used
        return self._outside, None, used

    def _note_pause(self) -> None:
        """A spool is changed while the print is paused, but often recorded later: remember what was used by then."""
        if run := self._running():
            self._keep_taken(run[0], {**self._taken(run[0]), "paused_mm": run[2]})

    def _spool_of(self, job: dict[str, Any] | None) -> int | None:
        assert self.jobs
        sid = (
            job.get("spool_id")
            if job
            else self.jobs.kv_get(f"active_spool:{self.p.name}")
        )
        return int(sid) if sid else None

    async def take_so_far(
        self, spool_id: int, at_pause: bool = False
    ) -> dict[str, Any] | None:
        """Deduct what the running print has used from `spool_id`, when that is the spool it runs on: before the spool
        is weighed (`at_pause` False: up to now) or taken off (up to the last pause). None when it is not."""
        async with self._spool_lock:
            run = self._running()
            if not run or self._spool_of(run[1]) != spool_id:
                return None
            return await self._take(run, spool_id, at_pause)

    async def _take(
        self,
        run: tuple[str, dict[str, Any] | None, float],
        spool_id: int,
        at_pause: bool,
    ) -> dict[str, Any] | None:
        ref, job, used = run
        taken = self._taken(ref)
        if (
            at_pause
            and taken["paused_mm"] is not None
            and taken["paused_mm"] >= taken["mm"]
        ):
            used = taken["paused_mm"]
        mm = used - taken["mm"]
        if mm <= 0:
            return None
        grams = used_grams(job or {}, mm)
        error, price = None, None
        if self.spoolman and self.p.track_spool_usage:
            try:
                price = (await self.spoolman.use_length(spool_id, mm)).get(
                    "price_per_g"
                )
            except (httpx.HTTPError, KeyError, ValueError) as e:
                error = moonraker.why(e)
                log.warning("%s spool %s: %s", self.p.name, spool_id, error)
        cost = taken["cost"]
        taken["cost"] = (
            cost + grams * price
            if cost is not None and price and grams is not None
            else None
        )
        taken["mm"] = used
        self._keep_taken(ref, taken)
        if job and self.jobs:
            self.jobs.note(
                job["id"],
                f"spool {spool_id}: -{mm:.0f} mm so far"
                + (f", failed: {error}" if error else ""),
            )
        return {
            "code": f"S{spool_id}",
            "mm": round(mm),
            "grams": round(grams, 1) if grams is not None else None,
            "error": error,
        }

    async def change_spool(self, spool_id: int) -> dict[str, Any] | None:
        """Another spool goes on. During a print, what it used so far comes off the spool that leaves, and the rest will
        come off this one. Returns what was taken. A print with no spool on record is this spool's from the start."""
        async with self._spool_lock:
            run = self._running()
            if not run or (old := self._spool_of(run[1])) == spool_id:
                return None
            charged = await self._take(run, old, True) if old else None
            if run[1] and self.jobs:
                self.jobs.note(
                    run[1]["id"], f"spool {spool_id} put on", spool_id=spool_id
                )
            return charged

    async def _settle_outside(self, ev: Event) -> None:
        """A print started at the printer or from Mainsail ended: its filament comes off the loaded spool. Never raises."""
        if not self.jobs or not self.spoolman or not self.p.track_spool_usage:
            return
        async with self._spool_lock:
            sid = self._spool_of(None)
            mm = float(ev.data["filament_used_mm"]) - self._taken(self._outside)["mm"]
            self.jobs.kv_delete(f"spool_taken:{self._outside}")
            if not sid or mm <= 0:
                return
            name = str(ev.data.get("filename") or "a print").split("/")[-1]
            try:
                before = (await self.spoolman.spool(sid)).get("remaining_g")
                left = (await self.spoolman.use_length(sid, mm)).get("remaining_g")
            except (httpx.HTTPError, KeyError, ValueError) as e:
                text = (
                    f"S{sid} update for {name} ({mm:.0f} mm) failed: {moonraker.why(e)}"
                )
                log.warning("%s %s", self.p.name, text)
            else:
                text = f"S{sid}: {name}, started outside the warden, used " + (
                    f"{before - left:.0f} g; {left:.0f} g left"
                    if before is not None and left is not None
                    else f"{mm:.0f} mm"
                )
            self.store.add(
                Event(
                    self.p.name,
                    "outside_print_counted",
                    "info",
                    text,
                    {"spool_id": sid, "used_mm": round(mm)},
                    alert=False,
                )
            )

    async def settle_spool(
        self,
        job: dict[str, Any],
        used_mm: float | None,
        duration_s: float | None = None,
        deduct: bool = True,
    ) -> None:
        """Record what the print took (time, filament, grams, cost) and deduct it from the job's spool, less what was
        taken off an earlier spool (or before a weigh-in) during the print. Never raises."""
        if not self.jobs:
            return
        fields: dict[str, Any] = {}
        if duration_s:
            fields["print_duration_s"] = float(duration_s)
            if self.meter is None and self.p.print_w is not None:
                fields.update(await self._estimate_energy(job, float(duration_s)))
        if used_mm is not None:
            used_mm = max(0.0, used_mm)  # a print stopped after its first retraction
        if used_mm is None:
            if fields:
                self.jobs.note(job["id"], f"printed {duration_s:.0f} s", **fields)
            return
        async with self._spool_lock:
            # a swap during the print changed the job's spool after the caller read it
            sid = self.jobs.get(job["id"]).get("spool_id")
            taken = self._taken(job["id"])
            rest = max(0.0, used_mm - taken["mm"])
            fields.update(filament_used_mm=used_mm, grams_used=used_grams(job, used_mm))
            spool: dict[str, Any] | None = None
            note = f"used {used_mm:.0f} mm"
            if self.spoolman and sid:
                try:
                    if self.p.track_spool_usage and deduct and rest:
                        spool = await self.spoolman.use_length(int(sid), rest)
                        note = f"spool {sid}: -{rest:.0f} mm, {spool.get('remaining_g') or 0:.0f} g left"
                    else:
                        spool = await self.spoolman.spool(int(sid))
                except (httpx.HTTPError, KeyError, ValueError) as e:
                    why = moonraker.why(e)
                    log.warning("%s spool %s failed: %s", self.p.name, sid, why)
                    note = f"spool {sid} update for {rest:.0f} mm failed: {why}"
            grams, price = used_grams(job, rest), (spool or {}).get("price_per_g")
            if grams is not None and price and taken["cost"] is not None:
                fields["cost"] = round(taken["cost"] + grams * price, 2)
            self.jobs.kv_delete(f"spool_taken:{job['id']}")
            self.jobs.note(job["id"], note, **fields)

    async def recount_jobs(self) -> None:
        """Failed jobs recorded with no filament (a printer that zeroes its counters on cancel, a shutdown) get their
        time and filament from Moonraker's history. The spool is charged too, unless it was weighed or retired since."""
        if not self.jobs:
            return
        now = time.time()
        failed = self.jobs.list(self.p.name, 50, ("failed",))
        for j in failed:
            if (j.get("filament_used_mm") or 0) < 0:  # 0.32 stored a retraction
                self.jobs.note(
                    j["id"], "used no filament", filament_used_mm=0, grams_used=0
                )
        jobs = [
            j
            for j in failed
            if not j.get("filament_used_mm")
            and j.get("started_at")
            and RECOUNT_AFTER_S < now - float(j.get("finished_at") or 0) < RECOUNT_S
        ]
        if not jobs:
            return
        try:
            history = await moonraker.history(self.p.moonraker, 200)
        except (httpx.HTTPError, ValueError) as e:
            log.info("%s history unavailable: %s", self.p.name, moonraker.why(e))
            return
        found = reconcile.uncounted(jobs, history)
        if missed := {j["id"] for j in jobs} - {j["id"] for j, _, _ in found}:
            log.info(
                "%s: no filament in the printer's history for %s",
                self.p.name,
                ", ".join(sorted(missed)),
            )
        for job, used, duration in found:
            deduct = await self._still_counts(job)
            await self.settle_spool(job, used, duration, deduct)
            self.store.add(
                Event(
                    self.p.name,
                    "job_recounted",
                    "info",
                    f"{job['name']} ({job['id']}) ran {took(duration or 0)} and used {used:.0f} mm, from the printer's history"
                    + ("" if deduct else "; the spool's count was left alone"),
                    {"job_id": job["id"], "used_mm": round(used)},
                    alert=False,
                )
            )
            if not job.get("failure_cause"):
                self._blame_past_shutdown(job)

    def _blame_past_shutdown(self, job: dict[str, Any]) -> None:
        end = float(job["finished_at"])
        for e in self.store.query(self.p.name, since=end, limit=100000):
            if e["kind"] == "klippy_shutdown" and e["ts"] - end <= SHUTDOWN_AFTER_S:
                self._blame(job, e["data"])
                return

    async def _still_counts(self, job: dict[str, Any]) -> bool:
        """Whether a past job's filament is still missing from its spool: not since a scale reading, nor once retired."""
        sid = job.get("spool_id")
        if not (self.jobs and self.spoolman and sid):
            return False
        raw = self.jobs.kv_get(f"weighed:{sid}")
        if raw and float(json.loads(raw)["t"]) > float(job["finished_at"]):
            return False
        try:
            return not (await self.spoolman.spool(int(sid))).get("archived")
        except (httpx.HTTPError, KeyError, ValueError):
            return False

    async def _estimate_energy(
        self, job: dict[str, Any], duration_s: float
    ) -> dict[str, Any]:
        """Estimated energy fields from the printer's rated draw, for a printer with no power sensor."""
        assert self.p.print_w is not None
        start, end = job.get("started_at"), job.get("finished_at") or time.time()
        kwh = energy.estimate(
            duration_s, end - start if start else None, self.p.print_w, self.p.idle_w
        )
        out: dict[str, Any] = {"energy_kwh": round(kwh, 4), "energy_estimated": 1}
        price = await self._price()
        if price is not None:
            out["energy_cost"] = round(kwh * price, 3)
        return out

    async def _finish_timelapse(
        self,
        frames: Path,
        job: dict[str, Any] | None,
        deferred: Event | None,
        failed: int = 0,
    ) -> None:
        """Render the timelapse; a completion alert held back for it goes out afterwards, with or without the link,
        and says what is wrong with the frames. The last timelapse's frame count is kept for the Health page."""
        out = await timelapse.render(frames) if any(frames.glob("*.jpg")) else None
        layers = (job or {}).get("layers")
        wrong = timelapse.problems(frames, layers, failed)
        n = len(list(frames.glob("*.jpg"))) if frames.is_dir() else 0
        if self.jobs:
            self.jobs.kv_set(
                f"timelapse:{self.p.name}",
                json.dumps(
                    {
                        "at": time.time(),
                        "frames": n,
                        "layers": layers,
                        "problems": wrong,
                    }
                ),
            )
        if wrong:
            text = "Timelapse: " + "; ".join(wrong)
            log.warning("%s %s", self.p.name, text)
            if job and self.jobs:
                self.jobs.note(job["id"], text)
            self.store.add(
                Event(
                    self.p.name,
                    "timelapse_problem",
                    "warning",
                    text,
                    {"frames": n, "layers": layers, "problems": wrong},
                )
            )
            if deferred:
                deferred.message += f" — {text[0].lower()}{text[1:]}"
        if out:
            rel = str(out.relative_to(self.cfg.storage_dir))
            url = f"{self.cfg.public_url}/files/{rel}"
            if job and self.jobs:
                self.jobs.note(job["id"], "timelapse rendered", timelapse=str(out))
            self.store.add(
                Event(
                    self.p.name,
                    "timelapse_ready",
                    "info",
                    f"Timelapse: {url}",
                    {"url": url},
                )
            )
            if deferred:
                deferred.message += f" — timelapse {url}"
        if deferred:
            await self._alert(deferred)

    async def _obico_echo(self, ev: Event, cam: str | None) -> None:
        """An Obico notice the warden already alerted on is logged, not sent again."""
        await asyncio.sleep(ECHO_WAIT_S)
        same = OBICO_ECHOES[ev.kind]
        prior = next(
            (
                e["kind"]
                for e in self.store.query(
                    self.p.name, since=ev.ts - ECHO_WINDOW_S, limit=50
                )
                if e["kind"] in same
            ),
            None,
        )
        ev.data["echo_of"] = prior
        if prior:
            ev.alert = False
            ev.message += f" (already reported as {prior})"
        await self.handle(ev, cam)

    async def reconcile_jobs(self) -> None:
        """Settle jobs whose outcome happened while the warden was down or disconnected. A start in flight holds
        start_lock, so pending jobs are left alone then."""
        if not self.jobs:
            return
        st = self.status()
        states = (
            ("printing",)
            if self.start_lock.locked()
            else ("printing", *reconcile.PENDING)
        )
        jobs = self.jobs.list(self.p.name, 20, states)
        settled: list[tuple[str, str]] = []
        history: list[dict[str, Any]] | None = []
        skew = 0.0
        if any(j["state"] == "printing" for j in jobs):
            try:
                history = await moonraker.history(self.p.moonraker)
                async with httpx.AsyncClient(timeout=10) as c:
                    skew = await clock_skew(self.p.moonraker, c) or 0.0
            except httpx.HTTPError as e:
                log.warning(
                    "%s history unavailable, printing jobs left as is: %s",
                    self.p.name,
                    e,
                )
                history = None
        for j in jobs:
            if j["state"] == "printing" and history is None:
                continue
            verdict = reconcile.decide(j, st, history or [], skew)
            if not verdict:
                continue
            state, note, used, duration = verdict
            fields: dict[str, Any] = {}
            if state == "printing":
                fields["started_at"] = time.time()
            elif state in ("done", "failed"):
                fields["finished_at"] = time.time()
                if state == "failed":
                    fields["error"] = note
            job = self.jobs.transition(j["id"], state, note, **fields)
            if self.bed and state in ("printing", "done", "failed"):
                self.bed.set_state(self.p.name, "occupied", note)
            if state in ("done", "failed"):
                await self.settle_spool(job, used, duration)
                await self.handle(
                    Event(
                        self.p.name,
                        "job_reconciled",
                        "info" if state == "done" else "warning",
                        f"{job['name']}: {note}",
                        {"job_id": job["id"], "state": state},
                        alert=False,
                    )
                )
                settled.append((state, f"{job['name']}: {note}"))
        if settled:
            # one alert for everything settled in this pass, not one per job
            await self._alert(
                Event(
                    self.p.name,
                    "jobs_reconciled",
                    "warning" if any(s == "failed" for s, _ in settled) else "info",
                    "While the warden was away: " + "; ".join(m for _, m in settled),
                    {"count": len(settled)},
                    alert=True,
                )
            )

    @property
    def reference_path(self) -> Path | None:
        bc = self.p.bed_check
        if not bc:
            return None
        return self.cfg.storage_dir / "reference" / f"{self.p.name}_{bc.camera}.jpg"

    async def _lit_frame(self, cam: str) -> bytes:
        """A frame with the work light on, as the reference was taken; the light is put back as it was."""
        prior = None
        if self.ha and self.p.light:
            prior = await self.ha.state(self.p.light)
            if prior != "on":
                await self.ha.light(self.p.light, True)
                await asyncio.sleep(2)
        try:
            return await cameras.fetch(
                self.p.cameras[cam],
                self.p.rotate.get(cam, 0),
                flip_v=self.p.flip_v.get(cam, False),
            )
        finally:
            if self.ha and self.p.light and prior == "off":
                await self.ha.light(self.p.light, False)

    async def ensure_pose(self) -> tuple[bool, str]:
        """Is the bed where the reference was taken? With rehome_y, an idle printer whose steppers were released is
        brought back by homing Y (and X if the pose sets it) and moving there; Z is never moved."""
        bc = self.p.bed_check
        if not bc or not bc.pose:
            return True, "no pose configured"
        th = self.mr.state.get("toolhead", {})
        if "z" in (th.get("homed_axes") or ""):
            self.rehomed_z = None
        ok, why = park.status(th, bc.pose, self.rehomed_z)
        if ok or not bc.rehome_y:
            return ok, why
        st = self.status()
        pos = th.get("position") or []
        if st.get("klippy") != "ready" or st.get("state") in ("printing", "paused"):
            return (
                False,
                f"{why}; not rehoming: printer is {st.get('state') or st.get('klippy')}",
            )
        if len(pos) < 3 or pos[2] < bc.pose.z - park.TOLERANCE_MM:
            return False, f"{why}; not rehoming: last Z is below the pose"
        try:
            await moonraker.gcode_script(self.p.moonraker, park.rehome_script(bc.pose))
        except httpx.HTTPError as e:
            return False, f"{why}; rehome failed: {e}"
        self.rehomed_z = float(pos[2])
        await asyncio.sleep(1)
        ok, why = park.status(
            self.mr.state.get("toolhead", {}), bc.pose, self.rehomed_z
        )
        await self.handle(
            Event(
                self.p.name,
                "bed_rehomed",
                "warning",
                f"Homed Y and moved the bed to the check pose (Z untouched at {pos[2]:.0f}): {why}",
                alert=True,
            )
        )
        return ok, why

    async def capture_reference(self) -> Path:
        bc, ref = self.p.bed_check, self.reference_path
        if not bc or not ref:
            raise ValueError(f"{self.p.name} has no bed_check configured")
        if bc.camera not in self.p.cameras:
            raise ValueError(
                f"bed_check camera {bc.camera!r} is not one of {sorted(self.p.cameras)}"
            )
        at_pose, why = await self.ensure_pose()
        if not at_pose:
            raise ValueError(f"not at the bed-check pose: {why}")
        data = await self._lit_frame(bc.camera)
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_bytes(data)
        return ref

    async def check_bed(self, label: str | None = None) -> Check | None:
        """Compare the bed camera to the empty-bed reference. `label` is what a human knows the bed to be right
        now; labelled checks are the record auto_start is judged on. None when there is nothing to compare."""
        bc, ref = self.p.bed_check, self.reference_path
        self.check_skipped = None
        if not (bc and ref and ref.exists() and bc.camera in self.p.cameras):
            self.check_skipped = (
                "bed_check config, camera or empty-bed reference missing"
            )
            return None
        at_pose, why = await self.ensure_pose()
        if not at_pose:
            self.check_skipped = f"not at the bed-check pose: {why}"
            return None
        try:
            data = await self._lit_frame(bc.camera)
        except (httpx.HTTPError, OSError, ValueError) as e:
            log.warning("%s bed check: camera failed: %s", self.p.name, e)
            self.check_skipped = f"camera failed: {e}"
            return None
        snap = cameras.save(
            self.cfg.storage_dir, self.p.name, f"bedcheck-{label or 'adhoc'}", data
        )
        sc = bedcheck.score(ref.read_bytes(), data, bc.region)
        check = Check(
            time.time(),
            label,
            sc,
            sc <= bc.threshold,
            str(snap.relative_to(self.cfg.storage_dir)),
        )
        if self.bed:
            self.bed.record(self.p.name, check)
        return check

    def bed_history(self) -> list[Check]:
        """Labelled checks taken against the current reference, newest first."""
        bc, ref = self.p.bed_check, self.reference_path
        if not (self.bed and bc and ref and ref.exists()):
            return []
        since = ref.stat().st_mtime
        return [
            c
            for c in self.bed.labelled(self.p.name, bc.min_agreements * 3)
            if c.ts >= since
        ]

    async def mark_clear(self, note: str) -> dict[str, Any]:
        """A human says the bed is empty. The first time, that frame becomes the reference; afterwards it is a
        labelled check that the vision verdict is graded against."""
        if not self.bed:
            raise ValueError("bed ledger unavailable")
        st = self.status()
        if st.get("state") in ("printing", "paused"):
            raise ValueError(
                f"{self.p.name} is still printing ({st['activity']}); clear the bed after the print ends"
            )
        self.bed.set_state(self.p.name, "clear", note)
        if self.ha:
            await self.ha.clear_notification(f"print_warden_bed_{self.p.name}")
        out: dict[str, Any] = {"printer": self.p.name, "state": "clear"}
        ref = self.reference_path
        if ref and not ref.exists() and self.p.bed_check:
            try:
                await self.capture_reference()
                out["reference"] = "captured"
            except (httpx.HTTPError, OSError, ValueError) as e:
                out["reference"] = f"capture failed: {e}"
        elif (check := await self.check_bed("clear")) is None:
            out["check"] = {"skipped": self.check_skipped}
        else:
            out["check"] = {
                "score": round(check.score, 4),
                "clear": check.clear,
                "agrees": check.agrees,
            }
            if not check.clear:
                await self.handle(
                    Event(
                        self.p.name,
                        "bed_check_disagrees",
                        "warning",
                        f"Bed marked clear, but {check.score:.1%} of it differs from the empty-bed reference",
                        alert=True,
                        snapshot=check.snapshot,
                    )
                )
        return out

    async def _after_print(
        self, job: dict[str, Any] | None = None, kind: str | None = None
    ) -> None:
        """Once the toolhead has parked: a check labelled occupied, the footprint check of a completed print (its
        hint re-sends the outcome prompt), and the phone button that clears the bed."""
        await asyncio.sleep(BED_SETTLE_S)
        check = None
        try:
            check = await self.check_bed("occupied")
        except Exception:
            log.exception("%s post-print bed check", self.p.name)
        if check and job and kind == "print_complete":
            try:
                verdict = self.footprint_verdict(job, check)
            except (OSError, ValueError) as e:
                log.warning("%s footprint check: %s", self.p.name, e)
                verdict = None
            if verdict and verdict.hint and self.ha:
                await self.ha.notify_actionable(
                    f"How did {job['name']} turn out?",
                    f"{self.p.name}: {verdict.hint}. Confirm below.",
                    outcome.first(job["id"], True),
                    image=f"{self.cfg.public_url}/files/{check.snapshot}"
                    if check.snapshot
                    else None,
                    tag=outcome.tag(job["id"]),
                )
        if self.ha:
            await self.ha.notify_actionable(
                f"Clear the bed on {self.p.name}",
                "Tap when the bed is empty. Starts stay blocked until then.",
                [(f"PRINT_WARDEN_BEDCLEAR_{self.p.name}", "Bed cleared")],
                tag=f"print_warden_bed_{self.p.name}",
            )

    def footprint_verdict(
        self, job: dict[str, Any], check: Check
    ) -> footprint.Verdict | None:
        """The part-on-bed verdict for a finished job against a bed-check frame, recorded on the job; None without a
        camera calibration, reference or gcode."""
        raw = self.jobs.kv_get(f"bed_calibration:{self.p.name}") if self.jobs else None
        ref = self.reference_path
        if not (raw and ref and ref.exists() and check.snapshot and job.get("gcode")):
            return None
        cal = json.loads(raw)
        bed = tuple(cal["bed"])
        h = footprint.calibration([tuple(c) for c in cal["corners"]], bed)
        verdict = footprint.analyse(
            ref.read_bytes(),
            (self.cfg.storage_dir / check.snapshot).read_bytes(),
            h,
            footprint.first_layer(Path(job["gcode"]).read_text(errors="ignore")),
            bed,
        )
        if self.jobs:
            self.jobs.note(
                job["id"],
                f"footprint check: {verdict.inside:.0%} of the footprint and {verdict.outside:.0%} of the rest "
                "of the bed changed",
                outcome_hint=verdict.hint,
            )
        return verdict

    async def _outcome_prompt(
        self, job: dict[str, Any], ev: Event, cam: str | None
    ) -> None:
        """The end photo with Good / Failed (or the failure reasons, for a cancelled or errored print). Sent whatever
        the quiet hours: it waits on the phone until someone looks, like the bed-clear prompt. A print that stopped with
        a Klipper error is diagnosed first, and its prompt leads with the cause."""
        if ev.kind == "print_error":
            job = await self._diagnose(job)
        if not self.ha:
            return
        snap = (
            self.cfg.storage_dir / ev.snapshot
            if ev.snapshot
            else (await self._snap(cam, None, None) if cam else None)
        )
        image = (
            f"{self.cfg.public_url}/files/{snap.relative_to(self.cfg.storage_dir)}"
            if snap
            else None
        )
        completed = ev.kind == "print_complete"
        cal = job.get("calibration")
        if cal and completed and cal["kind"] in calibration.KINDS:
            await self.ha.notify_actionable(
                f"Which section of the {cal['kind']} tower looked best?",
                f"{self.p.name}: sections count from the bottom. The answer is saved to the spool.",
                calibration.choices(job["id"], cal, 1),
                image=image,
                tag=outcome.tag(job["id"]),
            )
            return
        cause = job.get("failure_cause")
        if cause and cause != "unknown":
            await self.ha.notify_actionable(
                f"{job['name']} stopped: {failures.label(cause)}",
                f"{self.p.name}: {failures.HINTS.get(cause, '')}. Klipper said: {job.get('failure_detail') or ''}",
                outcome.first(job["id"], False, known_error=True),
                image=image,
                tag=outcome.tag(job["id"]),
            )
            return
        await self.ha.notify_actionable(
            f"How did {job['name']} turn out?"
            if completed
            else f"Why did {job['name']} fail?",
            f"{self.p.name}: {ev.kind.removeprefix('print_')}. The label feeds the failure stats.",
            outcome.first(job["id"], completed),
            image=image,
            tag=outcome.tag(job["id"]),
        )

    async def _diagnose(self, job: dict[str, Any]) -> dict[str, Any]:
        """Record why a print stopped with an error: Klipper's messages and Moonraker's gcode store (best effort)."""
        if not self.jobs:
            return job
        st = self.mr.state
        messages = [
            str(st.get("print_stats", {}).get("message") or ""),
            str(st.get("webhooks", {}).get("state_message") or "")
            if st.get("webhooks", {}).get("state") == "shutdown"
            else "",
        ]
        try:
            store = await moonraker.gcode_store(self.p.moonraker)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("%s gcode store: %s", self.p.name, e)
            store = []
        fields = failures.diagnose(messages, store)
        return self.jobs.note(
            job["id"], f"stopped: {failures.label(fields['failure_cause'])}", **fields
        )

    async def _first_layer_prompt(self, ev: Event) -> None:
        """A look at the first layers with Looks good / Cancel buttons bound to the printing job. Skipped in quiet
        hours and for prints the warden did not start a job for."""
        job = self.jobs.find_active(self.p.name) if self.jobs else None
        if not (self.ha and job) or await self.quiet():
            return
        cam = (
            "nozzle" if "nozzle" in self.p.cameras else next(iter(self.p.cameras), None)
        )
        snap = await self._snap(cam, None, None) if cam else None
        image = (
            f"{self.cfg.public_url}/files/{snap.relative_to(self.cfg.storage_dir)}"
            if snap
            else None
        )
        await self.ha.notify_actionable(
            f"First layers on {self.p.name}",
            f"{job['name']} is at layer {ev.data.get('layer')}. Does it look right?",
            [
                (f"PRINT_WARDEN_FIRSTLAYER_{job['id']}", "Looks good"),
                (f"PRINT_WARDEN_CANCEL_{job['id']}", "Cancel print"),
            ],
            image=image,
            tag=f"print_warden_fl_{job['id']}",
        )

    async def paused_by_tap(self, job: dict[str, Any], who: str) -> None:
        """After an operator's Pause: the way back, and when the print cancels itself."""
        if not self.ha:
            return
        await self.ha.notify_actionable(
            f"{self.p.name} is paused",
            f"{job['name']}: paused ({who})."
            + (
                f" It cancels itself at {at}, heaters off, unless resumed."
                if (at := self._cancel_at())
                else ""
            ),
            [
                (f"PRINT_WARDEN_RESUME_{job['id']}", "Resume"),
                (f"PRINT_WARDEN_CANCEL_{job['id']}", "Cancel print"),
            ],
            tag=f"print_warden_pause_{job['id']}",
        )

    async def _pause_prompt(self, ev: Event) -> None:
        """Obico paused the print: offer Resume / Cancel, bound to the job, regardless of quiet hours."""
        job = self.jobs.find_active(self.p.name) if self.jobs else None
        if not (self.ha and job):
            return
        image = ev.data.get("img_url") or (
            f"{self.cfg.public_url}/files/{ev.snapshot}" if ev.snapshot else None
        )
        await self.ha.notify_actionable(
            f"Obico paused {self.p.name}",
            f"{job['name']}: {ev.message}. Resume only if the print is fine."
            + (
                f" It cancels itself at {at}, heaters off."
                if (at := self._cancel_at())
                else ""
            ),
            [
                (f"PRINT_WARDEN_RESUME_{job['id']}", "Resume"),
                (f"PRINT_WARDEN_CANCEL_{job['id']}", "Cancel print"),
            ],
            image=image,
            tag=f"print_warden_pause_{job['id']}",
        )

    async def _disconnect_watch(self, since: float) -> None:
        """An idle printer's Klipper disconnect: alert only if it is not ready again within `DISCONNECT_GRACE_S` (a
        FIRMWARE_RESTART, or Klipper's own restart, takes seconds)."""
        await asyncio.sleep(DISCONNECT_GRACE_S)
        # back by notify_klippy_ready, or seen ready by a Moonraker reconnect that never sends one
        if self.klippy_ready_at >= since or self.status().get("klippy") == "ready":
            return
        if await self._mains_off():  # powered down while idle: not a fault
            return
        ev = Event(
            self.p.name,
            "klippy_disconnected",
            "critical",
            f"Klipper disconnected from Moonraker and not back after {DISCONNECT_GRACE_S:.0f} s",
            {"printing": False},
        )
        self.store.add(ev)
        await self._alert(ev)

    async def _restart_prompt(self, ev: Event) -> None:
        """Klipper shut down with no print running: the alert, with a Restart firmware button. A tap is a person
        deciding the printer is safe; the warden never restarts it on its own. Withdrawn once Klipper is ready."""
        assert self.ha
        await self.ha.notify_actionable(
            f"{self.p.name}: Klipper shut down",
            ev.message,
            [(f"PRINT_WARDEN_RESTART_{self.p.name}", "Restart firmware")],
            image=f"{self.cfg.public_url}/files/{ev.snapshot}" if ev.snapshot else None,
            tag=restart_tag(self.p.name),
        )

    async def capture_config(self) -> list[dict[str, Any]]:
        """Record this printer's Klipper config files; a change after the baseline is logged as `config_changed`.
        Returns the changes."""
        assert self.configs
        try:
            baseline, changes = await config_history.capture(
                self.configs,
                self.p.name,
                self.p.moonraker,
                ignore=self.p.config_ignore,
            )
        except httpx.HTTPError as e:
            log.info("%s config history: %s", self.p.name, e)
            return []
        if changes and not baseline:
            self.store.add(
                Event(
                    self.p.name,
                    "config_changed",
                    "info",
                    f"Klipper config changed: {config_history.summary(changes)}",
                    {"files": changes},
                )
            )
        return changes

    def _config_changed(self) -> list[str]:
        """Config files changed since this printer's last completed print (none without one on record)."""
        if not self.configs:
            return []
        good = next(
            (
                e["ts"]
                for e in self.store.query(self.p.name, limit=500)
                if e["kind"] == "print_complete"
            ),
            None,
        )
        return (
            self.configs.changes_since(self.p.name, good, self.p.config_ignore)
            if good
            else []
        )

    async def room_c(self) -> float | None:
        """The `room_sensor` reading in °C, or None with no sensor or no reading."""
        if not (self.ha and self.p.room_sensor):
            return None
        st = await self.ha.state_full(self.p.room_sensor)
        if not st:
            return None
        unit = (st.get("attributes") or {}).get("unit_of_measurement")
        return nudges.celsius(st.get("state"), unit)

    async def _snap(self, cam: str, into: Path | None, name: str | None) -> Path | None:
        try:
            data = await cameras.fetch(
                self.p.cameras[cam],
                self.p.rotate.get(cam, 0),
                flip_v=self.p.flip_v.get(cam, False),
            )
        except (httpx.HTTPError, OSError, ValueError) as e:
            log.warning("%s snapshot %s failed: %s", self.p.name, cam, e)
            if into is not None:
                self.snap_failed += 1
            return None
        if into is not None:
            into.mkdir(parents=True, exist_ok=True)
            path = into / f"{name}.jpg"
            path.write_bytes(data)
            return path
        return cameras.save(self.cfg.storage_dir, self.p.name, cam, data)

    async def quiet(self) -> bool:
        """Inside the quiet_hours window, or the quiet_entity in Home Assistant is in one of quiet_states. An
        unreadable entity is not quiet: alerts fail loud. Never quiet while the house is known to be away."""
        if presence.away():
            return False
        if policy.in_window(self.cfg.quiet_hours, datetime.now().astimezone()):
            return True
        if not (self.ha and self.cfg.quiet_entity):
            return False
        return await self.ha.state(self.cfg.quiet_entity) in self.cfg.quiet_states

    async def _alert(self, ev: Event, always: bool = False) -> None:
        """Critical (or `always`) goes out; info and warning respect the per-kind cooldown and quiet hours."""
        if not self.ha:
            return
        now = time.time()
        if (
            ev.severity != "critical"
            and not always
            and (
                now - self.last_alert.get(ev.kind, 0) < self.cfg.alert_cooldown_s
                or await self.quiet()
            )
        ):
            return
        self.last_alert[ev.kind] = now
        url = f"{self.cfg.public_url}/files/{ev.snapshot}" if ev.snapshot else None
        await self.ha.alert(
            self.p.name, ev.severity, ev.kind.replace("_", " "), ev.message, url
        )

    async def _light(self, on: bool) -> None:
        if not (self.ha and self.p.light):
            return
        if on:
            self.light_prior = await self.ha.state(self.p.light)
            await self.ha.light(self.p.light, True)
        elif self.light_prior == "off":
            await asyncio.sleep(2)
            await self.ha.light(self.p.light, False)

    def status(self) -> dict[str, Any]:
        """The live state, with `activity`: what the printer is doing, in words (`phase.describe`)."""
        st = self.mr.state
        ps = st.get("print_stats", {})
        out = {
            "printer": self.p.name,
            "moonraker_connected": self.mr.connected,
            "klippy": st.get("webhooks", {}).get("state"),
            "klippy_message": st.get("webhooks", {}).get("state_message"),
            "state": ps.get("state"),
            "filename": ps.get("filename"),
            "progress_pct": round(
                100 * float(st.get("virtual_sdcard", {}).get("progress") or 0), 1
            ),
            "print_duration_min": round(float(ps.get("print_duration") or 0) / 60, 1),
            "layer": (ps.get("info") or {}).get("current_layer"),
            "total_layers": (ps.get("info") or {}).get("total_layer"),
            "extruder": {
                k: st.get("extruder", {}).get(k) for k in ("temperature", "target")
            },
            "bed": {
                k: st.get("heater_bed", {}).get(k) for k in ("temperature", "target")
            },
            "last_update_s_ago": round(time.time() - self.last_update)
            if self.last_update
            else None,
            "timelapse_frames": len(list(self.job_dir.glob("*.jpg")))
            if self.job_dir and self.job_dir.exists()
            else 0,
        }
        out["activity"] = phase.describe(out)[1]
        return out
