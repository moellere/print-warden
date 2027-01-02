"""Heaters confirmed off (Phase 81), cancelled prints that record their use (82), filament off the right spool (83)."""

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

from print_warden import moonraker, reconcile, rules, server, spools
from print_warden import watcher as watcher_mod
from print_warden.config import Rules
from print_warden.events import Event
from print_warden.rules import RuleEngine
from tests.test_low_spool import phone  # noqa: F401 (fixture)
from tests.test_monitoring import (  # noqa: F401 (fixtures)
    _paused,
    _printing_job,
    _settle,
    mr_calls,
    w,
)
from tests.test_server import _printing_on, client  # noqa: F401 (fixture)
from tests.test_spools import FakeSpoolman

REC = Path(__file__).parent / "data" / "recordings" / "garagex4-cancel.jsonl"


# --- Phase 81 ---------------------------------------------------------------


@pytest.fixture
def stubborn(monkeypatch, mr_calls, w):  # noqa: F811
    """heaters_off that fails `fail` times, then works; the grace and waits run fast."""
    plan = {"fail": 2, "error": httpx.ReadTimeout("")}

    async def heaters_off(base):
        mr_calls.append("heaters_off")
        if plan["fail"]:
            plan["fail"] -= 1
            if plan["error"]:
                raise plan["error"]
            return
        for h in ("extruder", "heater_bed"):
            w.mr.state[h]["target"] = 0

    monkeypatch.setattr(watcher_mod.moonraker, "heaters_off", heaters_off)
    return plan


def _kinds(w):  # noqa: F811
    return [(e["kind"], e["message"]) for e in reversed(w.store.query("p"))]


async def test_a_failed_switch_off_is_retried_until_the_targets_read_zero(
    w,  # noqa: F811
    mr_calls,  # noqa: F811
    stubborn,
    monkeypatch,
):
    async def quiet():
        return True

    monkeypatch.setattr(w, "quiet", quiet)
    _paused(w, _printing_job(w.jobs), state="standby", targets=(0, 80))
    await w._cool_after_failure("print_cancelled")
    assert mr_calls == ["heaters_off"] * 3
    # one critical alert, then the all-clear, which quiet hours do not hold back
    assert w.ha.alerts == ["critical", "warning"]
    (_, left), (_, off) = _kinds(w)
    assert "bed" in left and "no answer in time" in left and "()" not in left
    assert "off now, after 3 tries" in off
    assert json.loads(w.jobs.kv_get("cooled_by:p"))["by"] == "the warden"
    assert w.jobs.kv_get("cooling:p") is None


async def test_a_command_klipper_took_but_did_not_act_on_is_not_believed(
    w,  # noqa: F811
    mr_calls,  # noqa: F811
    stubborn,
    monkeypatch,
):
    stubborn.update(error=None, fail=2)
    monkeypatch.setattr(watcher_mod, "COOL_REALERT_S", 0)
    _paused(w, None, state="standby", targets=(0, 80))
    await w._cool_after_failure("print_cancelled")
    assert w.ha.alerts == ["critical", "critical", "warning"]
    assert "target has not changed" in _kinds(w)[0][1] and "try 2" in _kinds(w)[1][1]


async def test_retries_end_with_a_new_print_and_wait_out_a_start(
    w,  # noqa: F811
    mr_calls,  # noqa: F811
    stubborn,
):
    stubborn["fail"] = 10**6
    _paused(w, None, state="standby", targets=(0, 80))
    task = asyncio.create_task(w._cool_after_failure("print_cancelled"))
    while not mr_calls:
        await asyncio.sleep(0)
    w.mr.state["print_stats"]["state"] = "printing"
    await asyncio.wait_for(task, 5)
    n = len(mr_calls)
    w.mr.state["print_stats"]["state"] = "standby"
    stubborn["fail"] = 0
    async with w.start_lock:
        task = asyncio.create_task(w._cool_after_failure("print_cancelled"))
        await asyncio.sleep(0.03)
        assert len(mr_calls) == n and not task.done()
    # the start was refused: the heaters still go off
    await asyncio.wait_for(task, 5)
    assert len(mr_calls) == n + 1


async def test_a_lost_connection_or_a_warden_restart_does_not_end_it(
    w,  # noqa: F811
    mr_calls,  # noqa: F811
):
    _paused(w, None, state="standby", targets=(0, 80))
    w.mr.connected = False
    task = asyncio.create_task(w._cool_after_failure("print_cancelled"))
    await asyncio.sleep(0.03)
    assert mr_calls == [] and not task.done()
    w.mr.connected = True
    await asyncio.wait_for(task, 5)
    assert mr_calls == ["heaters_off"]

    _paused(w, None, state="standby", targets=(0, 80))
    w.jobs.kv_set(
        "cooling:p", json.dumps({"kind": "print_cancelled", "at": time.time() - 60})
    )
    w._resume_cooling()
    await _settle(w)
    assert mr_calls == ["heaters_off"] * 2
    # one from long ago is dropped: heaters on now are somebody's preheat
    _paused(w, None, state="standby", targets=(0, 80))
    w.jobs.kv_set("cooling:p", json.dumps({"kind": "print_cancelled", "at": 0}))
    w._resume_cooling()
    await _settle(w)
    assert mr_calls == ["heaters_off"] * 2 and w.jobs.kv_get("cooling:p") is None


def test_errors_say_something():
    assert moonraker.why(httpx.ReadTimeout("")) == "no answer in time"
    assert moonraker.why(httpx.ConnectError("")) == "ConnectError"
    assert moonraker.why(ValueError("x")) == "x"


# --- Phase 82 ---------------------------------------------------------------


def test_the_recorded_x4_cancel_keeps_its_time_and_filament():
    eng, st, out = RuleEngine("x4", Rules()), {}, []
    for line in REC.read_text().splitlines():
        r = json.loads(line)
        if r["kind"] not in ("snapshot", "status"):
            continue
        for obj, fields in r["data"].items():
            if isinstance(fields, dict):
                st.setdefault(obj, {}).update(fields)
        out += eng.evaluate(st, None, 1000.0 + r.get("t", 0))
    (ev,) = [e for e in out if e.kind == "print_cancelled"]
    assert ev.data["filament_used_mm"] == pytest.approx(374.2, abs=0.1)
    assert ev.data["print_duration"] == pytest.approx(174.3, abs=0.1)
    assert "after 3 min (" in ev.message


def _ps(state, used=0.0, dur=0.0, fn="a.gcode"):
    return {
        "print_stats": {
            "state": state,
            "filename": fn,
            "filament_used": used,
            "print_duration": dur,
        },
        "webhooks": {"state": "ready", "state_message": "Shutdown due to webhooks"},
    }


def test_a_shutdown_reports_the_use_once():
    eng = RuleEngine("p", Rules())
    eng.evaluate(_ps("standby"), None, 1)
    eng.evaluate(_ps("printing"), None, 2)
    eng.evaluate(_ps("printing", 500, 60), None, 3)
    (down,) = eng.evaluate(_ps("printing", 500, 60), "notify_klippy_shutdown", 4)
    assert down.data["filament_used_mm"] == 500 and down.data["print_duration"] == 60
    (after,) = eng.evaluate(_ps("error", 500, 60), None, 5)
    assert after.kind == "print_error" and after.data["filament_used_mm"] is None
    # the next print starts from nothing
    eng.evaluate(_ps("printing"), None, 6)
    (ev,) = eng.evaluate(_ps("standby", fn=""), None, 7)
    assert ev.data["filament_used_mm"] == 0


def test_how_long_a_print_ran():
    assert [rules.took(s) for s in (45, 2040, 5400)] == ["45 s", "34 min", "1.5 h"]


async def test_a_stop_button_right_after_the_reset_is_the_jobs_cause(w):  # noqa: F811
    job = _printing_job(w.jobs)
    w.jobs.transition(job["id"], "failed", finished_at=time.time())
    ev = Event("p", "klippy_shutdown", "critical", "x", {"cause": "emergency_stop"})
    w._blame_shutdown(ev)
    assert w.jobs.get(job["id"])["failure_cause"] == "emergency_stop"
    later = _printing_job(w.jobs)
    w.jobs.transition(later["id"], "failed", finished_at=time.time() - 60)
    w._blame_shutdown(ev)
    assert w.jobs.get(later["id"])["failure_cause"] is None


# --- Phase 83 ---------------------------------------------------------------


class Spools(FakeSpoolman):
    """Two PETG spools of 1,000 g at 3 g a metre."""

    def __init__(self, **left):
        super().__init__()
        f = {"id": 1, "material": "PETG", "name": "PETG", "vendor": {"id": 1}}
        for sid, g in ((2, 300.0), (6, 400.0)):
            self.raw[sid] = {
                "id": sid, "filament": f, "remaining_weight": g, "initial_weight": 1000, "price": 20,
                "spool_weight": 200,
            }  # fmt: skip

    async def use_length(self, sid, mm):
        self.raw[sid]["remaining_weight"] -= mm * 0.003
        return self._sum(self.raw[sid])

    def left(self):
        return [round(self.raw[s]["remaining_weight"], 1) for s in (2, 6)]


@pytest.fixture
def shop(monkeypatch, phone):  # noqa: F811
    sm = Spools()
    monkeypatch.setattr(server, "SPOOLMAN", sm)
    w = server.WATCHERS["testp"]  # noqa: F811
    monkeypatch.setattr(w, "spoolman", sm)
    monkeypatch.setattr(w, "ha", None)
    for j in server.JOBS.list("testp", 50, ("printing",)):
        server.JOBS.transition(j["id"], "failed")
    server.JOBS.kv_delete("spool_taken:outside:testp")
    server.JOBS.kv_set("active_spool:testp", "2")
    for sid in (2, 6):
        server.JOBS.kv_delete(f"weighed:{sid}")
    yield sm, w
    w.mr.state.pop("print_stats", None)
    server.JOBS.kv_delete("active_spool:testp")
    for sid in (2, 6):
        server.JOBS.kv_delete(f"weighed:{sid}")


def _job(w):  # noqa: F811
    job = _printing_on("testp", "warden/p.gcode")
    server.JOBS.note(job["id"], "t", spool_id=2, filament_g=60.0, filament_m=20.0)
    return server.JOBS.get(job["id"])


def _use(w, mm, state="printing"):  # noqa: F811
    w.mr.state["print_stats"].update(filament_used=mm, state=state)


async def _end(w, job, mm):  # noqa: F811
    server.JOBS.transition(job["id"], "done")
    await w.settle_spool(job, mm, 60)
    return server.JOBS.get(job["id"])


async def test_a_swap_recorded_after_the_resume_splits_at_the_pause(shop):
    sm, w = shop  # noqa: F811
    job = _job(w)
    _use(w, 5000, "paused")
    w._note_pause()
    _use(w, 8000)
    r = await server.swap_spool("testp", "S6", "x")
    assert r["charged_to_previous"]["grams"] == 15 and sm.left() == [285, 400]
    # recording it again, or retiring the old one, takes nothing more
    assert (await server.set_active_spool("testp", 6))["charged_to_previous"] is None
    await server.retire_spool("S2", "x")
    done = await _end(w, job, 20000)
    assert sm.left() == [285, 355]
    assert done["spool_id"] == 6 and done["grams_used"] == 60
    assert done["cost"] == 1.2  # 60 g at 0.02, across both
    assert server.JOBS.kv_get(f"spool_taken:{job['id']}") is None


async def test_retired_first_then_the_new_one_recorded(shop):
    sm, w = shop  # noqa: F811
    job = _job(w)
    _use(w, 5000, "paused")
    w._note_pause()
    r = await server.retire_spool("S2", "x")
    assert r["counted_left_g"] == 285
    _use(w, 9000)
    await server.swap_spool("testp", "S6", "x")
    await _end(w, job, 20000)
    assert sm.left() == [285, 355]


async def test_a_weigh_in_during_a_print_is_not_charged_twice(shop):
    sm, w = shop  # noqa: F811
    job = _job(w)
    _use(w, 10000)
    r = await server.weigh_spool("S2", 470, "x")  # 270 g left: exactly as counted
    assert r["counted_g"] == 270 and r["remaining_g"] == 270
    await _end(w, job, 20000)
    assert sm.left() == [240, 400]


async def test_the_outgoing_reading_is_kept(shop):
    sm, w = shop  # noqa: F811
    job = _job(w)
    _use(w, 5000, "paused")
    w._note_pause()
    _use(w, 8000)
    await server.swap_spool("testp", "S6", "x", outgoing_gross_g=210)
    await _end(w, job, 20000)
    assert sm.left() == [10, 355]


async def test_a_mainsail_print_comes_off_the_loaded_spool(shop):
    sm, w = shop  # noqa: F811
    w.mr.state["print_stats"] = {"state": "printing", "filename": "benchy.gcode"}
    _use(w, 4000, "paused")
    w._note_pause()
    await server.swap_spool("testp", "S6", "x")
    data = {"filename": "benchy.gcode", "filament_used_mm": 10000.0}
    await w.handle(Event("testp", "print_complete", "info", "x", data))
    assert sm.left() == [288, 382]
    ev = next(e for e in w.store.query("testp") if e["kind"] == "outside_print_counted")
    assert "benchy.gcode, started outside the warden, used 18 g" in ev["message"]


async def test_moving_use_between_spools(shop, client):  # noqa: F811
    sm, _ = shop
    r = await server.move_spool_use("S2", "S6", 43.5, "x")
    assert sm.left() == [343.5, 356.5] and r["to"]["code"] == "S6"
    for a, b, g, why in (
        ("S2", "S2", 1, "two different"),
        ("S2", "S6", 0, "above 0"),
        ("S2", "S6", float("nan"), "above 0"),
        ("S2", "S6", 900, "more than its 1000 g"),
        ("S6", "S2", 400, "only 344 g"),
    ):
        with pytest.raises(ValueError, match=why):
            await server.move_spool_use(a, b, g, "x")
    assert sm.left() == [343.5, 356.5]


async def test_a_half_done_move_is_put_back(shop, monkeypatch):
    sm, _ = shop
    real = sm.update_spool

    async def update(sid, fields):
        if sid == 6:
            raise httpx.ConnectError("gone")
        return await real(sid, fields)

    monkeypatch.setattr(sm, "update_spool", update)
    with pytest.raises(httpx.ConnectError):
        await server.move_spool_use("S2", "S6", 10, "x")
    assert sm.left() == [300, 400]


def test_moved_needs_a_remaining_weight():
    with pytest.raises(ValueError, match="no remaining weight for S1"):
        spools.moved({"id": 1}, {"id": 2, "remaining_weight": 5}, 1)


# --- past jobs --------------------------------------------------------------


async def test_past_cancels_are_recounted_once(shop, monkeypatch):
    sm, w = shop  # noqa: F811
    now = time.time()
    job = _job(w)
    w.mr.state["print_stats"]["state"] = "standby"
    server.JOBS.transition(
        job["id"],
        "failed",
        started_at=now - 3600,
        finished_at=now - 1800,
        filament_used_mm=0,
    )
    down = {"cause": "emergency_stop", "state_message": "stop"}
    w.store.add(Event("testp", "klippy_shutdown", "critical", "x", down, now - 1799.2))
    past = [
        {
            "filename": "warden/p.gcode",
            "start_time": now - 3598,
            "status": "cancelled",
            "filament_used": 2000.0,
            "print_duration": 900.0,
        }
    ]

    async def history(base, limit=50):
        return past

    monkeypatch.setattr(watcher_mod.moonraker, "history", history)
    await w.recount_jobs()
    await w.recount_jobs()
    j = server.JOBS.get(job["id"])
    assert (j["filament_used_mm"], j["grams_used"], j["print_duration_s"]) == (2000, 6, 900)  # fmt: skip
    assert j["failure_cause"] == "emergency_stop" and sm.left() == [294, 400]
    # weighed since: the job is corrected, the spool is not charged again
    server.JOBS.note(job["id"], "t", filament_used_mm=0)
    server.JOBS.kv_set("weighed:2", json.dumps({"t": now, "g": 294, "by": "x"}))
    await w.recount_jobs()
    assert server.JOBS.get(job["id"])["filament_used_mm"] == 2000
    assert sm.left() == [294, 400]


def test_history_is_matched_by_file_and_start():
    job = {"remote_name": "a", "started_at": 1000}
    row = {"filename": "a", "start_time": 1005, "status": "cancelled", "filament_used": 9}  # fmt: skip
    assert reconcile.uncounted([job], [row]) == [(job, 9.0, None)]
    for other in (
        {"filename": "b"},
        {"start_time": 2000},
        {"status": "completed"},
        {"filament_used": 0},
    ):
        assert reconcile.uncounted([job], [{**row, **other}]) == []


def test_history_is_matched_when_the_printers_clock_is_off():
    job = {"remote_name": "a", "started_at": 1000, "finished_at": 2443}
    row = {"filename": "a", "start_time": 820, "status": "cancelled", "filament_used": 9, "total_duration": 1441}  # fmt: skip
    assert reconcile.uncounted([job], [row]) == [(job, 9.0, None)]
    for other in (
        {"filename": "b"},
        {"total_duration": 1300},
        {"total_duration": None},
        {"start_time": 820 - 2 * 86400},
        {"filament_used": -1},
    ):
        assert reconcile.uncounted([job], [{**row, **other}]) == []
    # the nearest print of the file decides
    again = {**row, "start_time": 1001, "filament_used": 5}
    assert reconcile.uncounted([job], [row, again]) == [(job, 5.0, None)]


async def test_a_retraction_is_not_filament_used(shop, monkeypatch):
    sm, w = shop  # noqa: F811
    job = _job(w)
    now = time.time()
    server.JOBS.transition(job["id"], "failed", started_at=now - 900, finished_at=now - 600, filament_used_mm=-1, grams_used=-0.003)  # fmt: skip

    async def history(base, limit=50):
        return []

    monkeypatch.setattr(watcher_mod.moonraker, "history", history)
    await w.recount_jobs()
    j = server.JOBS.get(job["id"])
    assert (j["filament_used_mm"], j["grams_used"]) == (0, 0)
    await w.settle_spool(j, -1.0)
    assert server.JOBS.get(job["id"])["filament_used_mm"] == 0
    assert sm.left() == [300, 400]
