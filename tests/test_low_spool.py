"""Spool weights that are checked (Phase 79) and the low-spool alert (Phase 80)."""

import dataclasses

import pytest

from print_warden import config, policy, server, spools
from tests.test_server import (  # noqa: F401 (fixtures)
    _printing_on,
    _ready_printer,
    clean_queues,
)
from tests.test_spools import FakeSpoolman, sm  # noqa: F401 (fixture)


@pytest.fixture
def phone(monkeypatch):
    sent, alerts = [], []

    async def notify(title, message, actions, image=None, tag=None, **kw):
        sent.append((title, message, [a[0] for a in actions], tag))
        return True

    async def alert(printer, severity, title, message, url=None):
        alerts.append((title, message))
        return True

    async def clear(tag):
        return True

    monkeypatch.setattr(server.HA, "notify_actionable", notify)
    monkeypatch.setattr(server.HA, "alert", alert)
    monkeypatch.setattr(server.HA, "clear_notification", clear)

    async def advance(printer):
        return {"action": "none", "why": "test"}

    monkeypatch.setattr(server, "advance_queue", advance)
    for sid in range(1, 4):
        for k in ("weighed", "weight_ok"):
            server.JOBS.kv_delete(f"{k}:{sid}")
    return sent, alerts


async def _new(vendor="Sunlu"):
    return await server.register_spool(vendor, "PETG", "white", "x")


async def test_loading_an_unweighed_spool_asks_until_confirmed(sm, phone):  # noqa: F811
    sent, _ = phone
    await _new()
    r = await server.swap_spool("testp", "S1", "x")
    assert "not weighed" in r["warnings"][-1]
    assert sent[-1][2] == ["PRINT_WARDEN_WEIGH_1", "PRINT_WARDEN_WEIGHTOK_1"]
    assert await server._on_ha_action("PRINT_WARDEN_WEIGHTOK_1", {}) is None
    n = len(sent)
    assert (await server.swap_spool("testp", "S1", "x"))["warnings"] == []
    assert len(sent) == n


async def test_a_spool_already_printed_from_is_not_asked_about(sm, phone):  # noqa: F811
    await _new()
    sm.raw[1]["remaining_weight"] = 600
    assert (await server.swap_spool("testp", "S1", "x"))["warnings"] == []
    assert phone[0] == []


async def test_a_new_spools_empty_weight_is_worked_out_or_refused(sm, phone):  # noqa: F811
    _, alerts = phone
    await _new()
    # 750 g on a 150 g cardboard spool sold as 1 kg
    why = await server._on_ha_action("PRINT_WARDEN_WEIGH_1", {"reply_text": "900"})
    assert "too light for 1000 g" in why and "180 g or more is missing" in why
    assert sm.raw[1]["remaining_weight"] == 1000 and alerts[-1][1] == why
    with pytest.raises(ValueError, match="too heavy"):
        await server.weigh_spool("S1", 1900, "x")
    r = await server.weigh_spool("S1", 1150, "x")
    assert (r["remaining_g"], r["flag"]) == (1000, None)
    assert sm.raw[1]["spool_weight"] == 150


async def test_a_short_new_spool_with_a_known_empty_weight(sm, phone):  # noqa: F811
    await _new()
    r = await server.weigh_spool("S1", 900, "x", empty_g=150)
    assert r["remaining_g"] == 750 and "holds 750 g, not the 1000 g" in r["flag"]


async def test_retiring_with_filament_still_counted_is_flagged(sm, phone):  # noqa: F811
    await _new()
    sm.raw[1]["remaining_weight"] = 324.5
    r = await server.retire_spool("S1", "x")
    assert r["counted_left_g"] == 324.5 and "still had 324 g" in r["flag"]
    assert spools.leftover_flag("S2", 12) is None
    assert spools.leftover_flag("S2", None) is None


def test_small_prints_need_the_tail_to_spare():
    ready = {"moonraker_connected": True, "klippy": "ready", "state": "standby"}
    job = {
        "state": "staged",
        "remote_name": "a",
        "material": "PLA",
        "filament_g": 5,
    }
    assert policy.can_start(job, ready, "PLA", spool_remaining_g=15)[0]
    ok, why = policy.can_start(job, ready, "PLA", spool_remaining_g=14)
    assert not ok and "needs 5 g and 10 g spare" in why[0]


@pytest.fixture
def printing(sm, phone, clean_queues, monkeypatch):  # noqa: F811
    """testp prints a 41 g job from S1, which has 60 g on the books."""
    f = {"id": 1, "material": "PETG", "name": "PETG White", "vendor": {"id": 1}}
    sm.raw[1] = {"id": 1, "filament": f, "remaining_weight": 60.0}
    server.JOBS.kv_set("active_spool:testp", "1")
    job = _printing_on("testp", "warden/p.gcode")
    server.JOBS.note(job["id"], "t", spool_id=1, filament_g=41.0, filament_m=13.5)
    w = server.WATCHERS["testp"]
    monkeypatch.setattr(w, "spoolman", sm)
    monkeypatch.setattr(w, "ha", server.HA)
    quiet = {"on": False}

    async def is_quiet():
        return quiet["on"]

    monkeypatch.setattr(w, "quiet", is_quiet)
    return w, job, quiet


def _used(w, mm):
    w.mr.state["print_stats"]["filament_used"] = mm


async def test_one_alert_once_the_spool_is_low(printing, phone):
    w, job, quiet = printing
    _used(w, 6750)  # 20.5 g: 39.5 left
    await w._spool_low()
    assert phone[0] == []
    _used(w, 10125)  # 30.75 g: 29 left, 10 to go
    quiet["on"] = True
    await w._spool_low()
    assert phone[0] == []
    quiet["on"] = False
    await w._spool_low()
    await w._spool_low()
    assert len(phone[0]) == 1
    title, msg, acts, _ = phone[0][0]
    assert "nearly empty" in title and "29 g left on S1" in msg and "10 g more" in msg
    assert acts == [f"PRINT_WARDEN_PAUSE_{job['id']}"]


async def test_no_alert_after_a_swap_or_for_another_file(printing, phone):
    w, _, _ = printing
    _used(w, 12000)
    server.JOBS.kv_set("active_spool:testp", "2")
    await w._spool_low()
    server.JOBS.kv_set("active_spool:testp", "1")
    w.mr.state["print_stats"]["filename"] = "other.gcode"
    await w._spool_low()
    assert phone[0] == []


async def test_the_watch_runs_only_while_printing_and_when_on(printing, monkeypatch):
    w, _, _ = printing
    spawned = []

    def spawn(coro):
        coro.close()
        spawned.append(1)

    monkeypatch.setattr(w, "_spawn", spawn)
    w._spool_at = 0.0
    w._watch_spool()
    w._watch_spool()  # within the minute
    assert spawned == [1]
    w._spool_at = 0.0
    w.mr.state["print_stats"]["state"] = "paused"
    w._watch_spool()
    w.mr.state["print_stats"]["state"] = "printing"
    off = dataclasses.replace(w.cfg, upkeep=config.Upkeep(low_spool_g=0))
    monkeypatch.setattr(w, "cfg", off)
    w._watch_spool()
    assert spawned == [1]


async def test_pause_tap_is_bound_to_the_print_and_offers_the_way_back(
    printing, phone, monkeypatch
):
    w, job, _ = printing
    calls = []

    async def pause(url):
        calls.append(url)

    monkeypatch.setattr(server.moonraker, "pause_print", pause)
    tap = f"PRINT_WARDEN_PAUSE_{job['id']}"
    w.mr.state["print_stats"]["filename"] = "warden/other.gcode"
    assert "pause refused" in await server._on_ha_action(tap, {})
    w.mr.state["print_stats"]["filename"] = "warden/p.gcode"
    assert await server._on_ha_action(tap, {}) is None
    assert calls == [w.p.moonraker]
    assert phone[0][-1][2] == [
        f"PRINT_WARDEN_RESUME_{job['id']}",
        f"PRINT_WARDEN_CANCEL_{job['id']}",
    ]
    w.mr.state["print_stats"]["state"] = "paused"
    assert "not printing" in await server._on_ha_action(tap, {})


async def test_no_mcp_tool_pauses():
    assert not [t.name for t in await server.mcp.list_tools() if "pause" in t.name]
