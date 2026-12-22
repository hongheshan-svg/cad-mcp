"""Coverage of closed motion intervals is independent of the contact samples."""
import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.bend_guide import BendGuide, trial_bend_guide
from cadmcp.learn.bend_contact import _contact, envelope, inspect_profile, rectangles
from cadmcp.learn.slot_bridge import _box
from test_trial_feed_seat import config, scene


def guide(**changes):
    f = config()
    return BendGuide(**(dict(basis="rigid constant section", product=f.product,
        drive_from_product_mm=f.drive_from_product_mm, reference_mm=[0., 0., 0.],
        tangent_mm=[0., 0., -112.], radius_mm=180., angle_deg=55., length_mm=140.,
        before_mm=40., after_mm=50., width_mm=32., side_mm=13.6, thickness_mm=4.,
        wall_height_mm=8., depth_mm=2., min_web_mm=1.5, offset_mm=.1, tangent_error_mm=.1,
        edge_error_mm=.025, depth_error_mm=.05, center_error_yz_mm=(.2, .2), min_area_mm2=10.,
        min_clearance_mm=.2, profiles=[dict(inner_mm=10.5, outer_mm=o) for o in (10.5, 11.4)],
        project="Synthetic", revision="1", part_no="Trial01", material="AL6061") | changes))


@pytest.mark.parametrize("changes", [
    dict(radius_mm=15.), dict(angle_deg=91.), dict(thickness_mm=3.5),
    dict(side_mm=12.), dict(profiles=[dict(inner_mm=11., outer_mm=11.)]*2),
])
def test_invalid_domain(changes):
    with pytest.raises(ValidationError):
        guide(**changes)


def test_under_shoulder_neck_can_clear_a_line_but_not_the_turn():
    work, _ = scene()
    result = trial_bend_guide(guide(), work)
    old, new = result["trials"]
    assert old["issues"] == ["outer_clearance"]
    assert not new["issues"] and result["trial_index"] == 1
    assert new["intervals"] == 80 and new["min_area_mm2"] > 10 and new["min_margin_mm"] > 0
    assert result["trial"]["scene"]["solid_count"] == 3
    assert result["trial"]["arc"]["readback"] and result["trial"]["outlet"]["readback"]
    assert result["trial"]["spec"]["drawing"]["title_block"]["designer"] == "AI"
    assert not result["native_verified"] and result["status"] == "hold"
    assert not result["motion_authorized"] and not result["jobs"]


def test_error_consumes_clearance_and_short_parts_cannot_supply_extended_contact():
    work, _ = scene()
    q = guide(offset_mm=.35, before_mm=170., after_mm=125.)
    r = trial_bend_guide(q, work)
    assert {"inner_clearance", "arc_length", "entry_length"} <= set(r["trials"][1]["issues"])
    assert "trial" not in r
    q = guide()
    raw = envelope(work, q)
    for changes, reason in [(dict(min_area_mm2=1000.), "insufficient_area_bound"),
                            (dict(center_error_yz_mm=(25., 30.)), "stability")]:
        row = inspect_profile(guide(**changes), q.profiles[-1], raw)
        assert reason in row["issues"]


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
