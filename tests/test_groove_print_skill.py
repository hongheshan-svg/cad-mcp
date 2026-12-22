from pathlib import Path
from runpy import run_path

import pytest


check = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_groove_print.py"))["check_geometry"]
SPEC = dict(x=95, y=140, scale=4, nominal=8, lower=.03, upper=.06)


def glyphs(upper="+0.06", lower="+0.03"):
    return [(c, x, 134 + i * 2, x + 2, 135 + i * 2)
            for x, text in [(87, upper), (91, "8" + lower)] for i, c in enumerate(text)]


@pytest.mark.parametrize("x", [82, 93])
def test_reject_an_overall_line_running_through_the_printed_limits(x):
    segments = [((x, 100.5), (x, 179.5)), ((95, 123.5), (95, 156.5))]
    if x == 93:
        with pytest.raises(ValueError, match="overlaps"):
            check(glyphs(), segments, **SPEC)
    else:
        assert check(glyphs(), segments, **SPEC)["nearest_outer_line_gap_mm"] == 5


def test_print_requires_both_positive_signs_and_full_line():
    with pytest.raises(ValueError, match="missing full"):
        check(glyphs(), [((95, 123.5), (95, 153))], **SPEC)
    for text in (glyphs(lower="0.03"), glyphs(upper="+0.03", lower="+0.06")):
        with pytest.raises(ValueError, match="unexpected printed"):
            check(text, [((95, 123.5), (95, 156.5))], **SPEC)
