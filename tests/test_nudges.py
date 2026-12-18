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
