"""What a printer spends on a print besides printing, learnt from its own history."""

from print_warden import stats


def _job(gap, printer="p", state="done", printed=600.0):
    return {
        "printer": printer,
        "state": state,
        "started_at": 1000.0,
        "finished_at": 1000.0 + printed + gap,
        "print_duration_s": printed,
    }


def test_prep_is_the_median_gap_of_completed_prints():
    jobs = [_job(g) for g in (590, 600, 610)]
    assert stats.prep_s(jobs, "p") == 600
    # a long pause, a failed print, another printer and a job with no print time do not count
    odd = [
        _job(9000),
        _job(5, state="failed"),
        _job(5, printer="q"),
        {**_job(5), "print_duration_s": None},
    ]
    assert stats.prep_s(jobs + odd, "p") == 600
    assert stats.prep_s(jobs[:2], "p") == 0  # not enough prints yet


def test_only_recent_prints_count():
    old = [_job(60)] * 30
    new = [_job(600)] * stats.CORRECTION_WINDOW
    assert stats.prep_s(old + new, "p") == 600
