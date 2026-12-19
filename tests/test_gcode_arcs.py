"""G2/G3 arcs: the preview, the first-layer footprint and the bed-fit extents follow the curve, not just its ends."""

import math

from print_warden import checks, footprint, gcode_arcs, preview

# a 10 mm radius half circle from (110, 100) through (100, 110) to (90, 100), counter-clockwise around (100, 100)
HALF = "G1 X110 Y100 F3000\nG3 X90 Y100 I-10 J0 E5\n"


def test_an_arc_is_cut_into_chords_on_its_circle():
    pts = gcode_arcs.chords(110, 100, 90, 100, -10, 0, clockwise=False)
    assert pts[-1] == (90, 100) and len(pts) > 100
    assert all(abs(math.hypot(x - 100, y - 100) - 10) < 1e-6 for x, y in pts)
    assert max(y for _, y in pts) > 109.9  # over the top, not under
    cw = gcode_arcs.chords(110, 100, 90, 100, -10, 0, clockwise=True)
    assert min(y for _, y in cw) < 90.1  # the other way round
    full = gcode_arcs.chords(110, 100, 110, 100, -10, 0, clockwise=False)
    assert min(x for x, _ in full) < 90.1 and full[-1] == (110, 100)


def test_extents_include_the_bulge_of_an_arc():
    min_x, _, max_x, max_y = checks.gcode_facts(HALF)["extents"]
    assert min_x == 90.0 and max_x > 109.9
    assert max_y > 109.9  # the top of the curve; the end points alone say 100


def test_the_preview_draws_the_curve():
    segs = preview.segments(HALF)
    assert len(segs) > 100 and max(max(s[1], s[3]) for s in segs) > 109.9


def test_the_first_layer_follows_an_arc_and_the_move_after_it():
    gcode = HALF.replace("G1 X110", "G1 Z0.2\nG1 X110") + "G1 X80 Y100 E6\n"
    pts = footprint.first_layer(gcode)
    assert max(y for _, y in pts) > 109.9
    assert (
        min(x for x, _ in pts) <= 80.0
    )  # the straight move starts where the arc ended
    assert footprint.first_layer(
        "G1 Z0.2\nG1 X0 Y0\nG1 X5 Y0 E1\n"
    )  # G1 alone is unchanged
