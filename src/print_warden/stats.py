"""History and insight over the job ledger: how good Orca's estimates are on each printer, how often prints fail and
by what, and what printing used per month. Pure functions over job rows; only finished jobs (done/failed) count."""

from __future__ import annotations

import statistics
import time
from collections import defaultdict
from typing import Any

from .outcome import failed as _failed
from .outcome import reason as _reason

FINISHED = ("done", "failed")
CORRECTION_MIN_SAMPLES = 3
CORRECTION_WINDOW = 20
CORRECTION_CLAMP = (0.5, 2.0)
PREP_MAX_S = 3600.0
"""More than this between start and finish that was not printing is a pause or an outage, not prep."""


def _ratio(job: dict[str, Any]) -> float | None:
    est, actual = job.get("est_seconds"), job.get("print_duration_s")
    if job.get("state") != "done" or not est or not actual:
        return None
    return float(actual) / float(est)


def estimate_accuracy(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per (printer, quality): how long completed prints really took versus Orca's estimate."""
    groups: dict[tuple[str, str], list[float]] = defaultdict(list)
    for j in jobs:
        if (r := _ratio(j)) is not None:
            groups[(j["printer"], j.get("quality") or "?")].append(r)
    return [
        {
            "printer": p,
            "quality": q,
            "prints": len(rs),
            "median_actual_over_estimate": round(statistics.median(rs), 3),
            "worst": round(max(rs), 3),
        }
        for (p, q), rs in sorted(groups.items())
    ]


def correction(jobs: list[dict[str, Any]], printer: str) -> float:
    """Factor to apply to Orca's estimate on this printer: the median ratio of its recent completed prints, clamped;
    1.0 until there are enough of them."""
    rs = [
        r
        for j in reversed(jobs)
        if j["printer"] == printer and (r := _ratio(j)) is not None
    ]
    rs = rs[:CORRECTION_WINDOW]
    if len(rs) < CORRECTION_MIN_SAMPLES:
        return 1.0
    lo, hi = CORRECTION_CLAMP
    return round(min(hi, max(lo, statistics.median(rs))), 3)


def prep_s(jobs: list[dict[str, Any]], printer: str) -> float:
    """What this printer spends on a print besides printing (heating, homing, probing, purging): the median of its
    recent completed prints' start-to-finish time less their print time; 0 until there are enough of them."""
    gaps = []
    for j in reversed(jobs):
        if j["printer"] != printer or j.get("state") != "done":
            continue
        began, ended, printed = (
            j.get("started_at"),
            j.get("finished_at"),
            j.get("print_duration_s"),
        )
        if began and ended and printed:
            gap = float(ended) - float(began) - float(printed)
            if 0 <= gap <= PREP_MAX_S:
                gaps.append(gap)
    gaps = gaps[:CORRECTION_WINDOW]
    return (
        round(statistics.median(gaps)) if len(gaps) >= CORRECTION_MIN_SAMPLES else 0.0
    )


def failure_causes(jobs: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Per printer, how often each Klipper error cause stopped a print."""
    out: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for j in jobs:
        if j.get("failure_cause"):
            out[j["printer"]][j["failure_cause"]] += 1
    return {p: dict(sorted(c.items())) for p, c in sorted(out.items())}


def outcomes(jobs: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """Done vs failed grouped by `key` (printer, material or quality), with the commonest failure reasons. A human's
    label (outcome) wins over how the job ended; `labelled` says how many of the prints carry one."""
    done: dict[str, int] = defaultdict(int)
    failed: dict[str, int] = defaultdict(int)
    labelled: dict[str, int] = defaultdict(int)
    reasons: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for j in jobs:
        if j.get("state") not in FINISHED:
            continue
        k = str(j.get(key) or "?")
        labelled[k] += bool(j.get("outcome"))
        if not _failed(j):
            done[k] += 1
        else:
            failed[k] += 1
            reasons[k][_reason(j)] += 1
    out = []
    for k in sorted(set(done) | set(failed)):
        n = done[k] + failed[k]
        top = sorted(reasons[k].items(), key=lambda kv: -kv[1])[:3]
        out.append(
            {
                key: k,
                "prints": n,
                "done": done[k],
                "failed": failed[k],
                "failure_rate": round(failed[k] / n, 3),
                "labelled": labelled[k],
                "top_failures": [{"reason": r, "count": c} for r, c in top],
            }
        )
    return out


def monthly(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per calendar month (local time): prints, hours, grams, filament cost, kWh and energy cost of finished jobs."""
    rows: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for j in jobs:
        if j.get("state") not in FINISHED:
            continue
        month = time.strftime(
            "%Y-%m", time.localtime(j.get("finished_at") or j["created"])
        )
        r = rows[month]
        r["prints"] += 1
        r["failed"] += _failed(j)
        r["hours"] += (j.get("print_duration_s") or 0) / 3600
        r["grams"] += j.get("grams_used") or 0
        r["cost"] += j.get("cost") or 0
        r["kwh"] += j.get("energy_kwh") or 0
        r["energy_cost"] += j.get("energy_cost") or 0
    return [
        {
            "month": m,
            "prints": int(r["prints"]),
            "failed": int(r["failed"]),
            "hours": round(r["hours"], 1),
            "grams": round(r["grams"]),
            "cost": round(r["cost"], 2),
            "kwh": round(r["kwh"], 2),
            "energy_cost": round(r["energy_cost"], 2),
        }
        for m, r in sorted(rows.items())
    ]


def energy(jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per printer, over metered finished jobs: kWh, mean draw while printing, mean heat-up and energy cost."""
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for j in jobs:
        if j.get("state") in FINISHED and j.get("energy_kwh") is not None:
            by[j["printer"]].append(j)
    out = {}
    for p, js in sorted(by.items()):
        hours = sum((j.get("print_duration_s") or 0) for j in js) / 3600
        kwh = sum(j["energy_kwh"] for j in js)
        heat = [j["heatup_kwh"] for j in js if j.get("heatup_kwh") is not None]
        out[p] = {
            "prints": len(js),
            "kwh": round(kwh, 2),
            "avg_kw": round(kwh / hours, 3) if hours else None,
            "avg_heatup_kwh": round(sum(heat) / len(heat), 3) if heat else None,
            "energy_cost": round(sum(j.get("energy_cost") or 0 for j in js), 2),
        }
    return out
