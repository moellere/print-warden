"""G2/G3 arcs in gcode, for the readers that trace where the nozzle goes (the preview, the first-layer footprint and
the bed-fit extents). With arc fitting on, a slicer writes curves as G2 (clockwise) and G3 (counter-clockwise) moves
with I/J centre offsets, which Klipper runs with `[gcode_arcs]`; a reader that only knows G0/G1 loses them.

The arc subdivision is adapted from `render_gcode_layers.py` in 3d-model-optimizer by
https://github.com/agripnt (Apache-2.0 with his permission)."""

from __future__ import annotations

import math
import re

MOVE = re.compile(r"^G[0-3]\s", re.IGNORECASE)
ARC = re.compile(r"^G[23]\s", re.IGNORECASE)
AXES = re.compile(r"([XYZEIJ])(-?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE)
STEP_MM = 0.25
"""Chord length an arc is cut into."""
MAX_CHORDS = 128

Point = tuple[float, float]


def axes(line: str) -> dict[str, float]:
    """A move's words, upper-cased: X, Y, Z, E and an arc's I, J."""
    return {k.upper(): float(v) for k, v in AXES.findall(line)}


def chords(
    x0: float, y0: float, x1: float, y1: float, i: float, j: float, clockwise: bool
) -> list[Point]:
    """The points an arc from (x0, y0) to (x1, y1) around centre (x0 + i, y0 + j) passes through, after its start
    and ending at its end. Same start and end is a full circle."""
    r = math.hypot(i, j)
    if r <= 1e-6:
        return [(x1, y1)]
    cx, cy = x0 + i, y0 + j
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    full = math.hypot(x1 - x0, y1 - y0) < 1e-5
    if clockwise:
        da = -2.0 * math.pi if full else a1 - a0
        if da >= 0.0:
            da -= 2.0 * math.pi
    else:
        da = 2.0 * math.pi if full else a1 - a0
        if da <= 0.0:
            da += 2.0 * math.pi
    n = max(2, min(MAX_CHORDS, math.ceil(abs(da) * r / STEP_MM)))
    pts = [
        (cx + r * math.cos(a0 + da * k / n), cy + r * math.sin(a0 + da * k / n))
        for k in range(1, n)
    ]
    return pts + [(x1, y1)]


def trace(line: str, x: float, y: float, ax: dict[str, float]) -> list[Point]:
    """The XY points a move from (x, y) passes through: its end for G0/G1, chords along the curve for G2/G3."""
    nx, ny = ax.get("X", x), ax.get("Y", y)
    if ARC.match(line) and ("I" in ax or "J" in ax):
        return chords(
            x, y, nx, ny, ax.get("I", 0.0), ax.get("J", 0.0), line[:2].upper() == "G2"
        )
    return [(nx, ny)]
