from print_warden import nudges

H = 3600.0


def test_a_bed_reminder_needs_a_waiting_job_and_time():
    bed = {"state": "occupied", "since": 0.0}
    now = 13 * H
    assert nudges.bed_reminder_due(bed, False, 1, None, now)
    assert not nudges.bed_reminder_due(bed, False, 0, None, now)  # nothing waits
    assert not nudges.bed_reminder_due(bed, True, 1, None, now)  # printing
    assert not nudges.bed_reminder_due(bed, False, 1, None, 11 * H)  # too soon
    assert not nudges.bed_reminder_due(
        {"state": "clear", "since": 0.0}, False, 1, None, now
    )
    assert not nudges.bed_reminder_due(bed, False, 1, now - 23 * H, now)  # sent today
    assert nudges.bed_reminder_due(bed, False, 1, now - 25 * H, now)


def test_stale_jobs_and_ago():
    now = 10 * 86400.0
    jobs = [
        {"id": "a", "created": 0.0},
        {"id": "b", "created": now - 86400},
        {"id": "c", "created": 0.0},
    ]
    assert [j["id"] for j in nudges.stale_jobs(jobs, {"c"}, now)] == ["a"]
    assert (nudges.ago(11 * 86400), nudges.ago(14 * H), nudges.ago(35 * 60)) == (
        "11 d",
        "14 h",
        "35 min",
    )


def test_status_says_how_long_the_bed_has_been_occupied():
    import time

    from print_warden import status

    p = {"state": "standby", "bed": "occupied", "bed_since": time.time() - 11 * 86400,
         "queue_jobs": [{"id": "x", "name": "cube", "material": "PETG", "est_seconds": 60, "move_to": [], "blocked": False}]}  # fmt: skip
    html = status.render({"printers": {"garagex4": p}})
    assert "Bed occupied for 11 d · <b>1 job(s) waiting</b>" in html


def test_when_a_printer_went_down():
    evs = [  # newest first
        {"kind": "klippy_shutdown", "ts": 300},
        {"kind": "klippy_disconnected", "ts": 200},
        {"kind": "klippy_ready", "ts": 100},
        {"kind": "klippy_shutdown", "ts": 50},
    ]
    assert nudges.down_since(evs) == 200
    assert nudges.down_since(evs[2:]) is None
    assert nudges.down_since([{"kind": "print_started", "ts": 9}, *evs[3:]]) is None
    h = 3600
    assert not nudges.down_reminder_due(None, None, 99 * h)
    assert not nudges.down_reminder_due(0, None, 11 * h)
    assert nudges.down_reminder_due(0, None, 12 * h)
    assert not nudges.down_reminder_due(0, 12 * h, 30 * h)
    assert nudges.down_reminder_due(0, 12 * h, 36 * h)
    assert nudges.down_reminder_due(
        40 * h, 12 * h, 52 * h
    )  # a new outage is not held by the last one's reminder


def test_a_room_warm_enough_to_restart():
    assert nudges.celsius("38.3", "°F") == 3.5
    assert nudges.celsius("7", "°C") == 7.0
    assert nudges.celsius("unavailable", "°C") is None
    assert not nudges.warm_enough(7.9, 5.0)
    assert nudges.warm_enough(8.0, 5.0)
    assert not nudges.warm_enough(None, 5.0) and not nudges.warm_enough(9.0, None)


def test_an_unmarked_bed_is_asked_about_once():
    unknown = {"state": "unknown", "since": None}
    assert nudges.unknown_bed_ask_due(unknown, False, False)
    assert not nudges.unknown_bed_ask_due(unknown, False, True)  # asked already
    assert not nudges.unknown_bed_ask_due(unknown, True, False)  # printing
    assert not nudges.unknown_bed_ask_due({"state": "clear"}, False, False)
