from print_warden.config import Rules
from print_warden.rules import RuleEngine


def _st(state, **extra):
    return {"print_stats": {"state": state, "filename": "warden/a.gcode", **extra}}


def _kinds(evs):
    return [e.kind for e in evs]


def test_start_and_complete_carry_filament_used():
    r = RuleEngine("p", Rules())
    r.evaluate(_st("standby"), None, now=0)
    assert "print_started" in _kinds(r.evaluate(_st("printing"), None, now=1))
    evs = r.evaluate(
        _st("complete", print_duration=3600, filament_used=1234.5), None, now=2
    )
    done = next(e for e in evs if e.kind == "print_complete")
    assert done.data["filament_used_mm"] == 1234.5
    assert done.data["print_duration"] == 3600


def test_heater_deviation_only_after_settling():
    r = RuleEngine("p", Rules(heater_deviation_c=5, heater_deviation_s=30))
    r.evaluate(_st("standby"), None, now=0)

    def at(temp, now):
        return r.evaluate(
            {**_st("printing"), "extruder": {"target": 200, "temperature": temp}},
            None,
            now=now,
        )

    at(25, 1)
    assert "heater_deviation" not in _kinds(at(100, 100))
    at(200, 200)
    at(180, 210)
    assert "heater_deviation" in _kinds(at(180, 250))
    assert "heater_deviation" not in _kinds(at(180, 300))


def test_stall_alerts_once():
    r = RuleEngine("p", Rules(stall_minutes=1))
    r.evaluate(_st("standby"), None, now=0)
    st = {**_st("printing"), "virtual_sdcard": {"progress": 0.5}}
    r.evaluate(st, None, now=1)
    assert "progress_stall" in _kinds(r.evaluate(st, None, now=100))
    assert "progress_stall" not in _kinds(r.evaluate(st, None, now=200))


def test_unreachable_alerts_after_a_minute():
    r = RuleEngine("p", Rules())
    first = r.evaluate({}, "transport_lost", now=1000)
    assert not first[0].alert
    later = r.evaluate({}, "transport_lost", now=1090)
    assert later[0].alert and later[0].severity == "critical"
    back = r.evaluate(_st("standby"), "snapshot", now=1100)
    assert back[0].kind == "moonraker_reconnected" and back[0].alert


def test_layer_from_z_ignores_hops():
    r = RuleEngine("p", Rules())
    r.evaluate(_st("standby"), None, now=0)
    layers = []
    # a layer holds its Z for seconds; the hop to 0.6 lasts a fraction of one
    for t, z in (
        (1, 0.2),
        (3, 0.2),
        (3.2, 0.6),
        (3.4, 0.2),
        (5, 0.2),
        (5.2, 0.4),
        (7, 0.4),
    ):
        for e in r.evaluate(
            {**_st("printing"), "gcode_move": {"gcode_position": [0, 0, z]}},
            None,
            now=t,
        ):
            if e.kind == "layer_changed":
                layers.append(e.data["layer"])
    assert layers == [1, 2]


import pytest

from print_warden.rules import classify_shutdown, watched_object


@pytest.mark.parametrize(
    "msg,cause",
    [
        ("Heater extruder not heating at expected rate", "heater_not_heating"),
        ("MCU 'mcu' shutdown: ADC out of range", "thermistor_out_of_range"),
        ("Lost communication with MCU 'mcu'", "mcu_comm_lost"),
        ("MCU 'mcu' shutdown: Timer too close", "mcu_timing"),
        ("TMC 'stepper_x' reports error: GSTAT: reset=1", "tmc_driver_error"),
        ("something new", "unknown"),
    ],
)
def test_classify_shutdown(msg, cause):
    assert classify_shutdown(msg)[0] == cause


def test_shutdown_event_carries_the_cause():
    r = RuleEngine("p", Rules())
    st = {"webhooks": {"state_message": "MCU 'mcu' shutdown: ADC out of range"}}
    ev = r.evaluate(st, "notify_klippy_shutdown", now=1000)[0]
    assert ev.data["cause"] == "thermistor_out_of_range" and "thermistor" in ev.message


def test_watched_objects():
    assert all(
        watched_object(n)
        for n in (
            "fan",
            "heater_fan hotend_fan",
            "filament_switch_sensor runout",
            "temperature_sensor mcu",
        )
    )
    assert not any(
        watched_object(n) for n in ("fan_feedback", "extruder", "heater_bed")
    )


def _printing(**objs):
    return {**_st("printing"), **objs}


def test_fan_stall_needs_a_tachometer_and_time():
    r = RuleEngine("p", Rules(fan_stall_s=10))
    r.evaluate(_st("standby"), None, now=1000)
    assert "fan_stalled" not in _kinds(
        r.evaluate(_printing(fan={"speed": 1.0, "rpm": None}), None, now=1001)
    )
    stalled = {"fan": {"speed": 0.8, "rpm": 0}}
    r.evaluate(_printing(**stalled), None, now=1002)
    assert "fan_stalled" not in _kinds(r.evaluate(_printing(**stalled), None, now=1008))
    assert "fan_stalled" in _kinds(r.evaluate(_printing(**stalled), None, now=1013))
    assert "fan_stalled" not in _kinds(r.evaluate(_printing(**stalled), None, now=1030))
    r.evaluate(_printing(fan={"speed": 0.8, "rpm": 5000}), None, now=1031)
    r.evaluate(_printing(**stalled), None, now=1032)
    assert "fan_stalled" in _kinds(r.evaluate(_printing(**stalled), None, now=1050))


def test_runout_fires_on_the_edge_only():
    r = RuleEngine("p", Rules())
    r.evaluate(_st("standby"), None, now=1000)
    s = "filament_switch_sensor runout"
    r.evaluate(
        _printing(**{s: {"filament_detected": True, "enabled": True}}), None, now=1001
    )
    evs = r.evaluate(
        _printing(**{s: {"filament_detected": False, "enabled": True}}), None, now=1002
    )
    assert "filament_runout" in _kinds(evs)
    evs = r.evaluate(
        _printing(**{s: {"filament_detected": False, "enabled": True}}), None, now=1003
    )
    assert "filament_runout" not in _kinds(evs)
    r2 = RuleEngine("p", Rules())
    r2.evaluate(_st("standby"), None, now=1000)
    r2.evaluate(
        _printing(**{s: {"filament_detected": True, "enabled": False}}), None, now=1001
    )
    evs = r2.evaluate(
        _printing(**{s: {"filament_detected": False, "enabled": False}}), None, now=1002
    )
    assert "filament_runout" not in _kinds(evs)


def test_board_and_configured_temperature_limits():
    r = RuleEngine("p", Rules(temp_limits={"chamber": 45}))
    mcu = "temperature_sensor mcu_temp"
    chamber = "temperature_sensor chamber"
    other = "temperature_sensor enclosure"
    hot = {
        mcu: {"temperature": 80},
        chamber: {"temperature": 50},
        other: {"temperature": 90},
    }
    evs = r.evaluate({**_st("standby"), **hot}, None, now=1000)
    assert sorted(e.data["sensor"] for e in evs if e.kind == "over_temperature") == [
        chamber,
        mcu,
    ]
    assert not r.evaluate({**_st("standby"), **hot}, None, now=1001)
    r.evaluate({**_st("standby"), mcu: {"temperature": 72}}, None, now=1002)
    assert (
        r.evaluate({**_st("standby"), mcu: {"temperature": 76}}, None, now=1003) == []
    )
    r.evaluate({**_st("standby"), mcu: {"temperature": 60}}, None, now=1004)
    assert _kinds(
        r.evaluate({**_st("standby"), mcu: {"temperature": 76}}, None, now=1005)
    ) == ["over_temperature"]


def test_first_layer_check_once_per_print():
    r = RuleEngine("p", Rules(first_layer_check=2))
    r.evaluate(_st("standby"), None, now=1000)

    def layer(n, now):
        return r.evaluate(
            _printing(print_stats={"state": "printing", "info": {"current_layer": n}}),
            None,
            now=now,
        )

    r.evaluate(_st("printing"), None, now=1001)
    assert "first_layer_check" not in _kinds(layer(1, 1002))
    assert "first_layer_check" in _kinds(layer(2, 1003))
    assert "first_layer_check" not in _kinds(layer(3, 1004))
    assert RuleEngine("p", Rules(first_layer_check=0)).rules.first_layer_check == 0


def test_first_layer_check_not_sent_late_after_a_restart():
    r = RuleEngine("p", Rules(first_layer_check=2))
    st = {"print_stats": {"state": "printing", "info": {"current_layer": 150}}}
    r.evaluate(st, "snapshot", now=1000)
    st = {"print_stats": {"state": "printing", "info": {"current_layer": 151}}}
    assert "first_layer_check" not in _kinds(r.evaluate(st, None, now=1001))


def test_with_mains_off_downgrades_a_shutdown_without_losing_its_cause():
    from print_warden.rules import MAINS_OFF_HINT, with_mains_off

    r = RuleEngine("p", Rules())
    st = {"webhooks": {"state_message": "Lost communication with MCU 'mcu'"}}
    ev = with_mains_off(r.evaluate(st, "notify_klippy_shutdown", now=1000)[0])
    assert ev.kind == "klippy_shutdown"
    assert ev.severity == "info" and ev.alert is False
    assert ev.data["cause"] == "mcu_comm_lost" and ev.data["mains"] == "off"
    assert MAINS_OFF_HINT in ev.message


def test_m112_is_an_emergency_stop():
    from print_warden.rules import classify_shutdown

    assert classify_shutdown("Shutdown due to M112 command")[0] == "emergency_stop"


def test_a_cancel_that_resets_the_file_is_a_cancel():
    """garagex4's CANCEL_PRINT drops print_stats from printing straight to standby with the filename cleared."""
    eng = RuleEngine("p", Rules())
    st = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "printing", "filename": "warden/x.gcode"},
    }
    eng.evaluate(st, None, 10.0)
    out = eng.evaluate(
        {
            **st,
            "print_stats": {"state": "standby", "filename": "", "print_duration": 60},
        },
        None,
        11.0,
    )
    ev = next(e for e in out if e.kind == "print_cancelled")
    assert ev.data["filename"] == "warden/x.gcode" and "reset the file" in ev.message
    assert not [
        e
        for e in eng.evaluate(
            {**st, "print_stats": {"state": "standby", "filename": ""}}, None, 12.0
        )
        if e.kind == "print_cancelled"
    ]


def test_mainsails_emergency_stop_is_an_emergency_stop():
    msg = "Shutdown due to webhooks request\\nOnce the underlying issue is corrected, use the FIRMWARE_RESTART command"
    assert classify_shutdown(msg)[0] == "emergency_stop"
    assert classify_shutdown("Shutdown due to M112 command")[0] == "emergency_stop"


def test_the_vendor_cleanup_after_an_error_is_not_a_second_event():
    """On garagex4, an error is followed ~40 s later by the vendor CANCEL_PRINT (error -> standby, file reset)."""
    eng = RuleEngine("p", Rules())
    st = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "printing", "filename": "warden/x.gcode"},
    }
    eng.evaluate(st, None, 10.0)
    out = eng.evaluate(
        {
            **st,
            "print_stats": {
                "state": "error",
                "filename": "warden/x.gcode",
                "message": "Move out of range",
            },
        },
        None,
        11.0,
    )
    assert [e.kind for e in out if e.kind.startswith("print_")] == ["print_error"]
    later = eng.evaluate(
        {**st, "print_stats": {"state": "standby", "filename": ""}}, None, 50.0
    )
    assert not [e for e in later if e.kind.startswith("print_")]


def _replay_layers(name):
    """garagex4's own recording through the rule engine, state merged update by update as the watcher does."""
    import json
    from pathlib import Path

    path = Path(__file__).parent / "data" / "recordings" / f"garagex4-{name}.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    state = {"webhooks": {"state": "ready"}}
    for r in rows:
        if r["kind"] == "snapshot":
            for k, v in r["data"].items():
                state[k] = dict(v) if isinstance(v, dict) else v
    eng, layers, checks = RuleEngine("p", Rules()), [], []
    for r in rows:
        if r["kind"] != "status":
            continue
        for obj, fields in r["data"].items():
            state.setdefault(obj, {}).update(fields)
        for ev in eng.evaluate(state, None, 1000.0 + r["t"]):
            if ev.kind == "layer_changed":
                layers.append((ev.data["layer"], eng.z_now))
            elif ev.kind == "first_layer_check":
                checks.append(eng.z_now)
    return layers, checks


def test_garagex4_layers_are_counted_past_its_start_macro():
    """The X4 never sets print_stats.info, its start macro reports Z ~400 while probing, and it hops ~0.64 mm at each
    layer change: counting new Z maxima stopped at the probe height, so a timelapse got 3 frames. Settled heights
    count each real layer once, hops excluded, and the first-layer prompt waits for the real layer 2."""
    steps = [0.2, 0.44, 0.68, 0.92, 1.16, 1.4, 1.64, 1.88, 2.12]
    layers, checks = _replay_layers("shutdown")
    assert [round(z, 2) for _, z in layers][-len(steps) :] == steps
    assert [n for n, _ in layers][-len(steps) :] == list(range(1, len(steps) + 1))
    assert checks == [0.44]
    cancel, checks = _replay_layers("cancel")
    assert [round(z, 2) for _, z in cancel][-13:] == [
        *steps,
        2.36,
        2.6,
        2.84,
        3.08,
    ] and checks == [0.44]


def test_a_cold_room_is_not_a_wiring_fault():
    from print_warden.rules import cold_room

    msg = (
        "MCU 'mcu' shutdown: ADC out of range\n\nSensor 'extruder' temperature 4.174 not in range "
        "5.000:250.000"
    )  # fmt: skip  (wyolax1, 12/16, idle in an unheated house)
    assert cold_room(msg, printing=False)
    assert not cold_room(msg, printing=True)  # a hot extruder that drops is the wiring
    assert not cold_room(
        msg.replace("4.174", "-251.3"), printing=False
    )  # open thermistor
    assert not cold_room("MCU 'mcu' shutdown: ADC out of range", printing=False)
    r = RuleEngine("p", Rules())
    st = {"webhooks": {"state_message": msg}, "print_stats": {"state": "standby"}}
    ev = r.evaluate(st, "notify_klippy_shutdown", now=1000)[0]
    assert ev.data["cause"] == "cold_room" and ev.severity == "warning"
    assert "min_temp" in ev.message and "wiring fault" in ev.message


async def test_a_printer_that_never_comes_back_still_alerts(monkeypatch):
    import asyncio

    from print_warden import moonraker

    def refuse(*a, **kw):
        raise OSError("connection refused")

    signals = []
    clock = {"t": 1000.0}
    r = RuleEngine("p", Rules())
    events = []

    async def listener(state, signal):
        signals.append(signal)
        events.extend(r.evaluate(state, signal, now=clock["t"]))

    tries = {"n": 0}

    async def sleep(s):
        clock["t"] += s
        tries["n"] += 1
        if tries["n"] >= 20:
            raise asyncio.CancelledError

    monkeypatch.setattr(moonraker.websockets, "connect", refuse)
    monkeypatch.setattr(moonraker.asyncio, "sleep", sleep)
    c = moonraker.MoonrakerClient("ws://x/websocket", listener)
    try:
        await c.run()
    except asyncio.CancelledError:
        pass
    assert set(signals) == {
        "transport_lost"
    }  # never connected, still reported each try
    alerts = [e for e in events if e.alert]
    assert len(alerts) == 1 and alerts[0].severity == "critical"
    assert alerts[0].message == "Moonraker unreachable for 65 s"


def test_outage_lengths_read_as_time():
    from print_warden.rules import span

    assert (span(45), span(600), span(123294)) == ("45 s", "10 min", "34 h")
