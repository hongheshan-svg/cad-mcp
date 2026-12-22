from pathlib import Path
from runpy import run_path

import pytest

check_strip = run_path(str(Path(__file__).resolve().parents[1] / "skills/mechanical-drawing/scripts/check_balloon_strip.py"))["check_strip"]


def measure(axis, *, duplicate=False, dx=0, tip=10):
    def point(x, y):
        return [x, y] if axis == "x" else [y, x]

    lines = [(point(x, a), point(x, b)) for x in (0, 10) for a, b in [(0, 50), (60, 110)]]
    if duplicate:
        lines.append(lines[0])
    mark = dict(item="8", status="clear", printed_item=dict(status="verified", text="8"),
                native_tip_mm=point(10, 30), radial_stroke_mm=[point(8, 23), point(tip, 30)],
                circle_bounds_mm=point(2+dx, 17)+point(8+dx, 23))
    return check_strip(dict(balloons=[mark]), lines, ["8"], axis=axis, dimension=0, outline=10,
                       station=25, min_span=40, clearance=1.5)


@pytest.mark.parametrize("axis", ["x", "y"])
def test_margin_in_a_selected_view(axis):
    result = measure(axis)
    assert result["strip_clear"] and result["items"][0]["circle_gap_mm"] == 2
    assert not result["production_release"]
    assert not measure(axis, dx=1)["strip_clear"]
    assert not measure(axis, dx=-3)["strip_clear"]
    with pytest.raises(ValueError, match="ambiguous"):
        measure(axis, duplicate=True)
    with pytest.raises(ValueError, match="unverified"):
        measure(axis, tip=10.2)
