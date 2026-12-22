"""Links on the warden's pages stand out from the card behind them, in light and dark mode."""

import re

from print_warden import status


def _luminance(colour: str) -> float:
    h = colour.lstrip("#")
    h = "".join(c * 2 for c in h) if len(h) == 3 else h
    rgb = [int(h[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def test_links_have_enough_contrast_in_both_modes():
    assert "a{color:var(--link)}" in status.CSS
    modes = re.findall(r":root\{([^}]*--link:[^}]*)\}", status.CSS)
    assert len(modes) == 2
    for mode in modes:
        colours = dict(re.findall(r"--(\w+):(#[0-9a-fA-F]{3,6})", mode))
        for behind in ("bg", "card"):
            lo, hi = sorted((_luminance(colours["link"]), _luminance(colours[behind])))
            assert (hi + 0.05) / (lo + 0.05) >= 4.5, (behind, colours)
