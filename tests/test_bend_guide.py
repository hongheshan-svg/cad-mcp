"""Coverage of closed motion intervals is independent of the contact samples."""
import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.bend_guide import BendGuide, trial_bend_guide
from cadmcp.learn.bend_contact import _contact, envelope, inspect_profile, rectangles
from cadmcp.learn.slot_bridge import _box
from test_trial_feed_seat import scene


def test_never_credit_missing_material_in_a_contact_face():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.channel_export import _solid

    perforated = _solid(BRepAlgoAPI_Cut(_box(0, 2, -4, 4, -4, 4), _box(-1, 3, -1, 2, -2, 2)).Shape())
    cells = rectangles(perforated)
    assert 51 < sum((b-a)*(d-c) for a, b, c, d in cells) <= 52
    assert all(b <= -1 or a >= 2 or d <= -2 or c >= 2 for a, b, c, d in cells)


def test_trailing_arc_cannot_be_credited_after_the_center_passes_the_tangent():
    band = [(10., 10.9, -20., -19., 18.9, 20.1)]
    args = (band, 180., 10., 11.5, [0., 0.], [.1, .1], 0., .01)
    assert _contact(*args, True)["area_lower_mm2"] > 0
    assert _contact(*args, False)["area_lower_mm2"] == 0
