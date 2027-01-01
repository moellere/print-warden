import asyncio
import dataclasses
import json

import httpx
import pytest

from print_warden import config, moonraker
from print_warden import watcher as watcher_mod
from print_warden.events import Event, EventStore
from print_warden.jobs import JobStore
from print_warden.watcher import PrinterWatcher


async def test_subscription_adds_discovered_sensors(monkeypatch):
    objects = [
        "extruder",
        "fan",
        "heater_fan hotend_fan",
        "filament_switch_sensor runout",
        "temperature_sensor mcu",
        "gcode_macro X",
    ]

    def handler(req):
        assert req.url.path == "/printer/objects/list"
        return httpx.Response(200, json={"result": {"objects": objects}})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        moonraker.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    c = moonraker.MoonrakerClient("ws://x/websocket", None, "http://x")
    subs = await c._objects()
    for name in (
        "fan",
        "heater_fan hotend_fan",
        "filament_switch_sensor runout",
        "temperature_sensor mcu",
        "print_stats",
    ):
        assert name in subs
    assert "gcode_macro X" not in subs


async def test_subscription_falls_back_without_objects_list(monkeypatch):
    def handler(req):
        return httpx.Response(503)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        moonraker.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    subs = await moonraker.MoonrakerClient(
        "ws://x/websocket", None, "http://x"
    )._objects()
    assert subs == moonraker.SUBSCRIBE


class FakeHA:
    def __init__(self):
        self.alerts, self.prompts, self.cleared = [], [], []

    async def alert(self, printer, severity, title, message, snapshot_url=None):
        self.alerts.append(severity)
        return True

    async def notify_actionable(self, title, message, actions, image=None, tag=None):
        self.prompts.append((title, [a for a, _ in actions], image, tag))
        return True

    async def clear_notification(self, tag):
        self.cleared.append(tag)
        return True

    async def state(self, entity):
        return None

    async def light(self, entity, on):
        return None


@pytest.fixture
def w(tmp_path, monkeypatch):
    async def fetch(url, rotate=0, timeout=8.0, flip_v=False):
        return b"\xff\xd8jpeg"

    monkeypatch.setattr(watcher_mod.cameras, "fetch", fetch)
    p = config.Printer(
        name="p", moonraker="http://127.0.0.1:9", cameras={"nozzle": "http://cam"}
    )
    cfg = config.Config(
        printers={"p": p},
        ha=None,
        obico_url=None,
        obico_webhook_secret=None,
        storage_dir=tmp_path,
        keep_days=14,
        host="h",
        port=1,
        public_url="http://w",
        quiet_hours=None,
    )
    jobs = JobStore(tmp_path / "jobs.db")
    pw = PrinterWatcher(cfg, p, EventStore(tmp_path / "e.db"), FakeHA(), jobs)
    return pw


def _printing_job(jobs):
    j = jobs.create(printer="p", name="part", remote_name="warden/a.gcode")
    for s in ("staged", "printing"):
        j = jobs.transition(j["id"], s)
    return j


async def test_quiet_hours_mute_info_and_warning_but_not_critical(w):
    w.cfg = dataclasses.replace(w.cfg, quiet_hours="00:00-23:59")
    for sev in ("info", "warning", "critical"):
        await w._alert(Event("p", f"k_{sev}", sev, "m", alert=True))
    assert w.ha.alerts == ["critical"]


async def test_cooldown_is_configurable(w):
    w.cfg = dataclasses.replace(w.cfg, alert_cooldown_s=0)
    for _ in range(2):
        await w._alert(Event("p", "k", "warning", "m", alert=True))
    assert w.ha.alerts == ["warning", "warning"]


async def test_first_layer_prompt_is_bound_to_the_job(w):
    job = _printing_job(w.jobs)
    await w._first_layer_prompt(
        Event("p", "first_layer_check", "info", "", {"layer": 2})
    )
    _, actions, image, tag = w.ha.prompts[0]
    assert actions == [
        f"PRINT_WARDEN_FIRSTLAYER_{job['id']}",
        f"PRINT_WARDEN_CANCEL_{job['id']}",
    ]
    assert (
        image
        and image.startswith("http://w/files/snapshots/")
        and tag == f"print_warden_fl_{job['id']}"
    )


async def test_first_layer_prompt_skipped_in_quiet_hours_or_without_a_job(w):
    await w._first_layer_prompt(
        Event("p", "first_layer_check", "info", "", {"layer": 2})
    )
    _printing_job(w.jobs)
    w.cfg = dataclasses.replace(w.cfg, quiet_hours="00:00-23:59")
    await w._first_layer_prompt(
        Event("p", "first_layer_check", "info", "", {"layer": 2})
    )
    assert w.ha.prompts == []


async def test_obico_pause_offers_resume_and_cancel(w):
    job = _printing_job(w.jobs)
    ev = Event(
        "p",
        "obico_failure",
        "critical",
        "Obico detected a failure and paused a.gcode",
        {
            "obico": {"event": {"type": "PrintFailure", "print_paused": True}},
            "img_url": "http://obico/i.jpg",
        },
        alert=True,
    )
    await w.handle(ev)
    await __import__("asyncio").gather(*w._tasks)
    _, actions, image, _ = w.ha.prompts[-1]
    assert actions == [
        f"PRINT_WARDEN_RESUME_{job['id']}",
        f"PRINT_WARDEN_CANCEL_{job['id']}",
    ]
    assert image == "http://obico/i.jpg"


async def test_quiet_entity_mutes_while_in_a_quiet_state(w):
    w.cfg = dataclasses.replace(
        w.cfg, quiet_entity="input_boolean.sleeping", quiet_states=("on",)
    )
    states = {"input_boolean.sleeping": "on"}

    async def state(entity):
        return states.get(entity)

    w.ha.state = state
    await w._alert(Event("p", "k1", "warning", "m", alert=True))
    await w._alert(Event("p", "k2", "critical", "m", alert=True))
    assert w.ha.alerts == ["critical"]
    states["input_boolean.sleeping"] = "off"
    await w._alert(Event("p", "k3", "warning", "m", alert=True))
    del states["input_boolean.sleeping"]
    await w._alert(Event("p", "k4", "warning", "m", alert=True))
    assert w.ha.alerts == ["critical", "warning", "warning"]


def test_quiet_entity_config(tmp_path):
    f = tmp_path / "printers.yaml"
    f.write_text(
        "printers:\n  p:\n    moonraker: http://p\n"
        "alerts:\n  quiet_entity: person.me\n  quiet_states: [not_home]\n"
    )
    cfg = config.load(f)
    assert cfg.quiet_entity == "person.me"
    assert cfg.quiet_states == ("not_home",)


async def test_outcome_prompt_after_a_print(w):
    job = _printing_job(w.jobs)
    await w._outcome_prompt(job, Event("p", "print_complete", "info", ""), "nozzle")
    _, actions, image, tag = w.ha.prompts[-1]
    assert actions == [
        f"PRINT_WARDEN_OUTCOME_{job['id']}:good",
        f"PRINT_WARDEN_OUTCOME_{job['id']}:failed",
    ]
    assert image and image.startswith("http://w/files/snapshots/")
    assert tag == f"print_warden_outcome_{job['id']}"
    await w._outcome_prompt(job, Event("p", "print_cancelled", "warning", ""), None)
    _, actions, image, _ = w.ha.prompts[-1]
    assert actions[0].endswith(":adhesion")
    assert image is None


def test_footprint_verdict_is_recorded_on_the_job(w, tmp_path):
    import json

    from print_warden.bedcheck import Check
    from tests.test_footprint import BED, CORNERS, _frame, _square_gcode

    w.p = dataclasses.replace(w.p, bed_check=config.BedCheck(camera="nozzle"))
    w.reference_path.parent.mkdir(parents=True, exist_ok=True)
    w.reference_path.write_bytes(_frame())
    gcode = tmp_path / "j.gcode"
    gcode.write_text(_square_gcode(100, 100, 140, 140))
    job = _printing_job(w.jobs)
    job = w.jobs.note(job["id"], "test", gcode=str(gcode))
    snap = tmp_path / "snapshots" / "after.jpg"
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_bytes(_frame())
    check = Check(0.0, "occupied", 0.0, True, "snapshots/after.jpg")
    assert w.footprint_verdict(job, check) is None
    w.jobs.kv_set("bed_calibration:p", json.dumps({"corners": CORNERS, "bed": BED}))
    verdict = w.footprint_verdict(job, check)
    assert verdict.hint.startswith("probably failed")
    assert w.jobs.get(job["id"])["outcome_hint"] == verdict.hint


async def test_a_finished_tower_asks_for_the_best_section(w):
    from print_warden import calibration

    job = _printing_job(w.jobs)
    job = w.jobs.note(
        job["id"],
        "t",
        calibration=calibration.spec("temp", calibration.values("temp", 200), 3),
    )
    await w._outcome_prompt(job, Event("p", "print_complete", "info", ""), None)
    title, actions, _, _ = w.ha.prompts[-1]
    assert title.startswith("Which section of the temp tower")
    assert actions[0] == f"PRINT_WARDEN_CALIB_{job['id']}:1"


def _paused(w, job, state="paused", klippy="ready", targets=(0, 0)):
    w.mr.connected = True
    w.mr.state = {
        "print_stats": {"state": state, "filename": job["remote_name"] if job else ""},
        "webhooks": {"state": klippy},
        "extruder": {"target": targets[0]},
        "heater_bed": {"target": targets[1]},
    }


@pytest.fixture
def mr_calls(monkeypatch, w):
    calls = []

    async def cancel(base):
        calls.append("cancel")

    async def heaters_off(base):
        calls.append("heaters_off")
        for h in ("extruder", "heater_bed"):
            w.mr.state.setdefault(h, {})["target"] = 0

    monkeypatch.setattr(watcher_mod.moonraker, "cancel_print", cancel)
    monkeypatch.setattr(watcher_mod.moonraker, "heaters_off", heaters_off)
    monkeypatch.setattr(watcher_mod, "PAUSE_POLL_S", 0.01)
    monkeypatch.setattr(watcher_mod, "COOL_SCALE", 0.0001)
    return calls


async def _settle(w):
    for _ in range(100):
        if not w._tasks:
            return
        await asyncio.sleep(0.01)


async def test_a_paused_print_nobody_answers_is_cancelled_heaters_off(w, mr_calls):
    w.cfg = dataclasses.replace(w.cfg, paused_cancel_minutes=0.001)
    job = _printing_job(w.jobs)
    _paused(w, job)
    w._watch_pause()
    await _settle(w)
    assert mr_calls == ["cancel"]
    assert w.ha.alerts == ["warning"]
    assert f"print_warden_pause_{job['id']}" in w.ha.cleared
    assert any("cancelled after" in e["note"] for e in w.jobs.get(job["id"])["log"])
    assert w.jobs.kv_get(f"paused_since:{job['id']}") is None


async def test_a_resume_ends_the_watch(w, mr_calls):
    w.cfg = dataclasses.replace(w.cfg, paused_cancel_minutes=0.05)
    job = _printing_job(w.jobs)
    _paused(w, job)
    w._watch_pause()
    await asyncio.sleep(0.03)
    _paused(w, job, state="printing")
    await _settle(w)
    assert mr_calls == []
    assert w.jobs.kv_get(f"paused_since:{job['id']}") is None


async def test_the_pause_start_survives_a_restart_and_zero_turns_it_off(w, mr_calls):
    import time

    job = _printing_job(w.jobs)
    _paused(w, job)
    w.cfg = dataclasses.replace(w.cfg, paused_cancel_minutes=0)
    w._watch_pause()
    await _settle(w)
    assert mr_calls == [] and not w._tasks
    w.cfg = dataclasses.replace(w.cfg, paused_cancel_minutes=30)
    w.jobs.kv_set(f"paused_since:{job['id']}", str(time.time() - 31 * 60))
    w._watch_pause()
    await _settle(w)
    assert mr_calls == ["cancel"]


async def test_heaters_still_on_after_a_failed_print_are_switched_off(w, mr_calls):
    job = _printing_job(w.jobs)
    _paused(w, job, state="error", targets=(210, 60))
    await w._cool_after_failure("print_error")
    assert mr_calls == ["heaters_off"]
    assert w.ha.alerts == ["warning"]
    for state, klippy, targets in (
        ("error", "ready", (0, 0)),  # already cold
        ("printing", "ready", (210, 60)),  # a new print started
        (
            "error",
            "shutdown",
            (210, 60),
        ),  # Klipper shut down: heaters are off and gcode would fail
    ):
        _paused(w, job, state=state, klippy=klippy, targets=targets)
        await w._cool_after_failure("print_cancelled")
    assert mr_calls == ["heaters_off"]


async def test_the_pause_alert_says_when_it_cancels(w, mr_calls):
    w.cfg = dataclasses.replace(w.cfg, paused_cancel_minutes=30)
    ev = Event("p", "print_paused", "warning", "Paused a.gcode: runout", alert=True)
    await w.handle(ev)
    assert "cancels itself at" in ev.message and (
        "AM" in ev.message or "PM" in ev.message
    )


async def test_cancel_print_switches_the_heaters_off(monkeypatch):
    seen = []

    def handler(req):
        seen.append((req.url.path, req.url.params.get("script")))
        return httpx.Response(200, json={"result": "ok"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        moonraker.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    await moonraker.cancel_print("http://x")
    assert seen == [
        ("/printer/print/cancel", None),
        ("/printer/gcode/script", "TURN_OFF_HEATERS"),
    ]


async def test_an_errored_print_is_diagnosed_and_offers_reprint(w, monkeypatch):
    async def store(base, count=40):
        return [
            {"message": "G1 X10 Y10", "type": "command"},
            {
                "message": "!! Must home axis first: 10.000 10.000 0.300 [0.000]",
                "type": "response",
            },
        ]

    monkeypatch.setattr(watcher_mod.moonraker, "gcode_store", store)
    job = _printing_job(w.jobs)
    w.mr.state = {
        "print_stats": {"state": "error", "message": ""},
        "webhooks": {"state": "ready"},
    }
    ev = Event(
        "p", "print_error", "critical", "Error a.gcode", {"filename": "warden/a.gcode"}
    )
    await w._outcome_prompt(w.jobs.get(job["id"]), ev, None)
    got = w.jobs.get(job["id"])
    assert got["failure_cause"] == "not_homed"
    assert "last command: G1 X10 Y10" in got["failure_detail"]
    title, actions, _, _tag = w.ha.prompts[-1]
    assert title == "part stopped: not homed"
    assert actions == [
        f"PRINT_WARDEN_REPRINT_{job['id']}",
        f"PRINT_WARDEN_OUTCOME_{job['id']}:failed",
    ]


async def test_an_unreadable_gcode_store_still_records_what_klipper_said(
    w, monkeypatch
):
    async def store(base, count=40):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(watcher_mod.moonraker, "gcode_store", store)
    job = _printing_job(w.jobs)
    w.mr.state = {"print_stats": {"state": "error", "message": "Lost communication with MCU 'mcu'"},
                  "webhooks": {"state": "shutdown", "state_message": "Lost communication with MCU 'mcu'"}}  # fmt: skip
    ev = Event(
        "p", "print_error", "critical", "Error a.gcode", {"filename": "warden/a.gcode"}
    )
    await w._outcome_prompt(w.jobs.get(job["id"]), ev, None)
    assert w.jobs.get(job["id"])["failure_cause"] == "mcu_comm_lost"


async def test_the_cooling_grace_is_per_printer_and_records_who_cooled(
    w, mr_calls, monkeypatch
):
    slept = []
    real_sleep = asyncio.sleep

    async def sleep(s):
        slept.append(s)
        await real_sleep(0)

    monkeypatch.setattr(watcher_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(watcher_mod, "COOL_SCALE", 1.0)
    w.p = dataclasses.replace(w.p, cool_after_error_s=30, cool_after_cancel_s=90)
    job = _printing_job(w.jobs)
    _paused(w, job, state="error", targets=(240, 80))
    await w._cool_after_failure("print_error")
    assert slept[-1] == 30 and mr_calls == ["heaters_off"]
    assert json.loads(w.jobs.kv_get("cooled_by:p"))["by"] == "the warden"
    _paused(
        w, job, state="standby", targets=(0, 0)
    )  # the printer's own CANCEL_PRINT got there first
    await w._cool_after_failure("print_cancelled")
    assert slept[-1] == 90 and mr_calls == ["heaters_off"]
    cooled = json.loads(w.jobs.kv_get("cooled_by:p"))
    assert (cooled["by"], cooled["kind"]) == ("the printer", "print_cancelled")


async def test_an_idle_shutdown_offers_a_restart_withdrawn_when_ready(w):
    st = {"webhooks": {"state_message": "Shutdown due to webhooks request"}}
    await w._on_update(st, "notify_klippy_shutdown")
    for t in list(w._tasks):
        await t
    assert w.ha.alerts == []  # the prompt is the alert
    _, actions, _, tag = w.ha.prompts[-1]
    assert actions == ["PRINT_WARDEN_RESTART_p"] and tag == "print_warden_restart_p"
    await w._on_update({}, "notify_klippy_ready")
    for t in list(w._tasks):
        await t
    assert "print_warden_restart_p" in w.ha.cleared


async def test_a_shutdown_mid_print_alerts_without_a_restart_button(w):
    _printing_job(w.jobs)
    st = {
        "webhooks": {"state_message": "Lost communication with MCU 'mcu'"},
        "print_stats": {"state": "printing"},
    }
    await w._on_update(st, "notify_klippy_shutdown")
    assert "critical" in w.ha.alerts
    assert not [p for p in w.ha.prompts if p[3] == "print_warden_restart_p"]


async def test_a_klipper_restart_is_not_an_alert_but_staying_gone_is(w, monkeypatch):
    monkeypatch.setattr(watcher_mod, "DISCONNECT_GRACE_S", 0.05)
    await w._on_update(
        {}, "notify_klippy_disconnected"
    )  # FIRMWARE_RESTART after an e-stop
    await w._on_update({}, "notify_klippy_ready")
    for t in list(w._tasks):
        await t
    assert w.ha.alerts == []
    await w._on_update({}, "notify_klippy_disconnected")
    for t in list(w._tasks):
        await t
    assert w.ha.alerts == ["critical"]
    last = w.store.query("p", since=0, limit=1)[0]
    assert last["kind"] == "klippy_disconnected" and "not back after" in last["message"]


async def test_a_klipper_disconnect_mid_print_alerts_at_once(w):
    _printing_job(w.jobs)
    await w._on_update(
        {"print_stats": {"state": "printing"}}, "notify_klippy_disconnected"
    )
    assert w.ha.alerts == ["critical"]


def _obico(kind, sev="warning"):
    return Event("p", kind, sev, f"Obico: {kind}", {"obico": {}}, alert=True)


async def test_an_obico_notice_the_warden_already_sent_is_not_sent_twice(
    w, monkeypatch
):
    import asyncio

    monkeypatch.setattr(watcher_mod, "ECHO_WAIT_S", 0.01)
    w.cfg = dataclasses.replace(w.cfg, alert_cooldown_s=0)
    # the warden already reported the error; Obico's PrintCancelled for the same print is logged, not sent
    w.store.add(Event("p", "print_error", "critical", "Move out of range", alert=True))
    await w.handle(_obico("obico_printcancelled"))
    await asyncio.gather(*w._tasks)
    assert w.ha.alerts == []
    logged = w.store.query("p", limit=1)[0]
    assert logged["kind"] == "obico_printcancelled"
    assert "already reported as print_error" in logged["message"]
    # Obico first: it waits, and the warden's pause lands inside the wait
    monkeypatch.setattr(watcher_mod, "ECHO_WAIT_S", 0.1)
    await w.handle(_obico("obico_printpaused"))
    w.store.add(Event("p", "print_paused", "warning", "Paused", alert=True))
    await asyncio.gather(*w._tasks)
    assert w.ha.alerts == []
    # nothing from the warden about it: sent
    monkeypatch.setattr(watcher_mod, "ECHO_WINDOW_S", -1.0)
    await w.handle(_obico("obico_printpaused"))
    await asyncio.gather(*w._tasks)
    assert w.ha.alerts == ["warning"]


async def test_jobs_settled_after_a_restart_are_one_alert(w, monkeypatch):
    from print_warden import moonraker

    w.cfg = dataclasses.replace(w.cfg, alert_cooldown_s=0)
    a = _printing_job(w.jobs)
    b = w.jobs.create(printer="p", name="other", remote_name="warden/b.gcode")
    for s in ("staged", "printing"):
        w.jobs.transition(b["id"], s, started_at=0)

    async def history(base_url, limit=50):
        return [
            {"filename": "warden/a.gcode", "status": "cancelled", "start_time": 1},
            {"filename": "warden/b.gcode", "status": "completed", "start_time": 1},
        ]

    monkeypatch.setattr(moonraker, "history", history)
    await w.reconcile_jobs()
    assert (w.jobs.get(a["id"])["state"], w.jobs.get(b["id"])["state"]) == (
        "failed",
        "done",
    )
    assert w.ha.alerts == ["warning"]
    kinds = [e["kind"] for e in w.store.query("p", limit=5)]
    assert kinds.count("job_reconciled") == 2


async def test_a_cold_room_shutdown_quotes_the_room_sensor(w):
    w.p = dataclasses.replace(w.p, room_sensor="sensor.shop_temperature")

    async def state_full(entity):
        assert entity == "sensor.shop_temperature"
        return {"state": "38.3", "attributes": {"unit_of_measurement": "°F"}}

    w.ha.state_full = state_full
    msg = "MCU 'mcu' shutdown: ADC out of range\nSensor 'extruder' temperature 4.174 not in range 5.000:250.000"
    await w._on_update({"webhooks": {"state_message": msg}}, "notify_klippy_shutdown")
    for t in list(w._tasks):
        await t
    ev = next(e for e in w.store.query("p", limit=5) if e["kind"] == "klippy_shutdown")
    assert ev["data"]["cause"] == "cold_room" and ev["data"]["room_c"] == 3.5
    assert "Room 3.5 °C." in ev["message"]


class _FakeWS:
    """One Moonraker websocket session: the messages it sends, then the connection closes."""

    def __init__(self, msgs):
        self.msgs = list(msgs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, m):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.msgs:
            raise StopAsyncIteration
        import json

        return json.dumps(self.msgs.pop(0))


def _drive(monkeypatch, sessions, after=None):
    """Run the watcher's real Moonraker loop over `sessions`, one per connect; `after(i)` runs after session i."""
    import asyncio
    import types

    from print_warden import moonraker

    queue = list(sessions)

    def connect(*a, **kw):
        if not queue:
            raise asyncio.CancelledError
        return _FakeWS(queue.pop(0))

    async def sleep(s):
        await asyncio.sleep(0)

    monkeypatch.setattr(moonraker.websockets, "connect", connect)
    monkeypatch.setattr(moonraker, "asyncio", types.SimpleNamespace(sleep=sleep))


def _status(klippy):
    return {
        "result": {
            "status": {
                "webhooks": {"state": klippy, "state_message": ""},
                "print_stats": {"state": "standby"},
            }
        }
    }


async def test_klipper_gone_reads_down_until_a_reconnect_sees_it_ready(w, monkeypatch):
    import asyncio

    monkeypatch.setattr(watcher_mod, "DISCONNECT_GRACE_S", 0.05)
    # Klipper goes away and no status update says so; then Moonraker itself drops
    _drive(monkeypatch, [[_status("ready"), {"method": "notify_klippy_disconnected"}]])
    with pytest.raises(asyncio.CancelledError):
        await w.mr.run()
    assert w.status()["klippy"] == "disconnected"  # not the last "ready" it heard
    # Moonraker comes back with Klipper ready, and sends no notify_klippy_ready for it
    _drive(monkeypatch, [[_status("ready")]])
    with pytest.raises(asyncio.CancelledError):
        await w.mr.run()
    assert w.status()["klippy"] == "ready"
    await asyncio.gather(*w._tasks)
    assert w.ha.alerts == []  # back inside the grace: no "not back after" alert
    # gone again and staying gone: the grace alert still comes
    _drive(monkeypatch, [[_status("ready"), {"method": "notify_klippy_disconnected"}]])
    with pytest.raises(asyncio.CancelledError):
        await w.mr.run()
    await asyncio.gather(*w._tasks)
    assert w.ha.alerts == ["critical"]


async def test_a_reconnect_does_not_keep_the_old_klipper_state(w, monkeypatch):
    import asyncio

    _drive(monkeypatch, [[_status("ready")], []])  # the second session never answers
    with pytest.raises(asyncio.CancelledError):
        await w.mr.run()
    assert w.status()["klippy"] is None


async def test_an_event_that_fails_to_handle_does_not_end_the_watch(w, monkeypatch):
    import asyncio

    real = w.handle
    calls = []

    async def handle(ev, cam=None):
        calls.append(ev.kind)
        if len(calls) == 1:
            raise RuntimeError("bug in one handler")
        await real(ev, cam)

    monkeypatch.setattr(w, "handle", handle)
    _drive(
        monkeypatch,
        [
            [
                _status("ready"),
                {"method": "notify_klippy_shutdown"},
                {"method": "notify_klippy_ready"},
            ],
            [_status("ready")],
        ],
    )
    with pytest.raises(
        asyncio.CancelledError
    ):  # the loop ran until told to stop, not until the bug
        await w.mr.run()
    assert calls[:2] == ["klippy_shutdown", "klippy_ready"]
    kinds = [e["kind"] for e in w.store.query("p", since=0, limit=10)]
    assert (
        "klippy_ready" in kinds and "moonraker_reconnected" in kinds
    )  # the second session was watched too
    await asyncio.gather(*w._tasks)


async def test_a_background_task_failure_is_logged(w, caplog):
    import asyncio

    async def boom():
        raise RuntimeError("lost alert")

    w._spawn(boom())
    await asyncio.sleep(0.01)
    assert "lost alert" in caplog.text and not w._tasks


async def test_a_config_edit_is_recorded_at_the_restart_and_named_on_a_failure(
    w, tmp_path, monkeypatch
):
    import asyncio
    import time

    from print_warden import moonraker
    from print_warden.config_history import ConfigStore

    files = {"printer.cfg": (1.0, "[extruder]\npressure_advance: 0.04\n")}

    async def config_files(base):
        return [
            {"path": p, "modified": m, "size": len(t)} for p, (m, t) in files.items()
        ]

    async def config_file(base, path):
        return files[path][1]

    monkeypatch.setattr(moonraker, "config_files", config_files)
    monkeypatch.setattr(moonraker, "config_file", config_file)
    w.configs = ConfigStore(tmp_path / "config.db")
    await w._on_update({}, "notify_klippy_ready")  # the baseline
    await asyncio.gather(*w._tasks)
    w.store.add(Event("p", "print_complete", "info", "done", ts=time.time() - 5))
    files["printer.cfg"] = (2.0, "[extruder]\npressure_advance: 0.08\n")
    await w._on_update({}, "notify_klippy_ready")  # the edit takes effect
    await asyncio.gather(*w._tasks)
    changed = [e for e in w.store.query("p", limit=10) if e["kind"] == "config_changed"]
    assert [e["message"] for e in changed] == [
        "Klipper config changed: printer.cfg (+1 −1)"
    ]
    _printing_job(w.jobs)
    await w.handle(
        Event("p", "print_error", "critical", "Move out of range", alert=True)
    )
    err = w.store.query("p", limit=1)[0]
    assert err["kind"] == "print_error"
    assert err["message"].endswith(
        "; Klipper config changed since the last good print: printer.cfg"
    )
    for t in list(w._tasks):  # the after-print prompts wait for minutes
        t.cancel()
