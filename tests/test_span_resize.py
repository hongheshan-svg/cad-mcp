
import pytest

from cadmcp.learn.step_change import _replay
from cadmcp.learn.step_pair import _bounds, _volume
from cadmcp.step_change import SpanResize
from test_guide_travel import box


def span(**kw):
    return SpanResize(**{**dict(name="Width", axis="X", station_mm=5., low_shift_mm=0.,
                                high_shift_mm=2., guard_mm=.5), **kw})


@pytest.mark.parametrize("axis", "XYZ")
def test_move_low_end_and_restore(axis):
    source = box(0, 0, 0, 10, 10, 10)
    resized, log = _replay(source, [], [span(axis=axis, low_shift_mm=2, high_shift_mm=-1)])
    j = "XYZ".index(axis)
    assert [b[j] for b in _bounds(resized)] == pytest.approx([2, 9])
    assert log[0]["volume_delta_mm3"] == pytest.approx(-300)
    restored, _ = _replay(resized, [], [span(axis=axis, low_shift_mm=-2, high_shift_mm=1)])
    assert _volume(restored) == pytest.approx(1000)
