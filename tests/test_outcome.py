import pytest

from print_warden import outcome, stats


def test_prompt_pages():
    assert [a for a, _ in outcome.first("j1", completed=True)] == [
        "PRINT_WARDEN_OUTCOME_j1:good",
        "PRINT_WARDEN_OUTCOME_j1:failed",
    ]
    cancelled = [a for a, _ in outcome.first("j1", completed=False)]
    assert cancelled == [a for a, _ in outcome.reasons("j1", 1)]
    every = [
        a.split(":")[1] for a, _ in outcome.reasons("j1", 1) + outcome.reasons("j1", 2)
    ]
    assert set(outcome.REASONS) <= set(every)
    assert all(len(outcome.reasons("j1", p)) <= 3 for p in (1, 2))


def test_parse_and_label():
    assert outcome.parse("abc123:layer_shift") == ("abc123", "layer_shift")
    with pytest.raises(ValueError):
        outcome.parse("abc123:explode")
    assert outcome.label("failed", "spaghetti")["outcome_reason"] == "spaghetti"
    with pytest.raises(ValueError):
        outcome.label("good", "adhesion")


def test_labels_win_in_the_stats():
    jobs = [
        {
            "state": "done",
            "material": "PLA",
            "outcome": "failed",
            "outcome_reason": "adhesion",
        },
        {
            "state": "failed",
            "material": "PLA",
            "error": "print_cancelled",
            "outcome": "good",
        },
        {"state": "failed", "material": "PLA", "error": "Klipper shutdown: heater"},
        {"state": "done", "material": "PLA"},
    ]
    (row,) = stats.outcomes(jobs, "material")
    assert (row["done"], row["failed"], row["labelled"]) == (2, 2, 2)
    assert {r["reason"] for r in row["top_failures"]} == {
        "adhesion",
        "klippy_shutdown",
    }


def test_how_an_unlabelled_job_ended_reads_as_a_cause():
    from print_warden import outcome

    cases = {
        "cancelled while the warden was away (history)": "cancelled",
        "Cancelled warden/6878e7d125_validate_cube_PETG.gcode after 0.0 h (the printer reset the file)": "cancelled",
        "klippy_shutdown while the warden was away (history)": "klippy_shutdown",
        "Error warden/x.gcode after 0.0 h: Move out of range": "print_error",
        "outcome unknown: not printing and not in Moonraker history": "unknown",
        None: "unknown",
        "heater fault: extruder": "heater fault",
    }
    for error, want in cases.items():
        assert outcome.error_reason(error) == want, error


def test_sign_off_cubes_are_tests():
    from print_warden import calibration

    assert calibration.is_signoff({"name": "validate_cube_garagex4"})
    assert calibration.is_test({"name": "x", "calibration": calibration.fault_spec()})
    assert not calibration.is_test({"name": "bracket"})
