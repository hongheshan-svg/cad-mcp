"""An adjacent operating rail is not a substitute for an outlet bearing."""
import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.feed_line import trial_feed_line
from cadmcp.feed_split import FeedSplit, _paired_bearing, guide_gap
from cadmcp.learn.slot_bridge import _box
from test_feed_index import station
from test_feed_line import request


def split(**changes):
    s = FeedSplit(**(dict(basis="independent split carriers", outlet_no="Test03", outlet_key="old_exit",
        brace_key="support", drive_key="drive", lip_keys=["left", "right"], outlet_length_mm=80.,
        outlet_width_mm=32, outlet_thickness_mm=4., outlet_depth_mm=2., rail_thickness_mm=12.,
        seam_mm=1., lip_rise_mm=.3, lip_inner_mm=12.6, side_inner_mm=13., side_height_mm=6.,
        second_brace_key="other", guide_error_mm=.15) | changes))
    template = request().feed.track
    return request(split=s, neighbors={key: template.model_copy(update=dict(file=key)) for key in
                   ["old_exit", "drive", "support", "other", "left", "right"]})


@pytest.mark.parametrize("changes", [
    dict(lip_keys=["right", "left2"]), dict(outlet_no="guide"), dict(second_brace_key="support"),
    dict(seam_mm=.2), dict(guide_error_mm=.05), dict(rail_thickness_mm=6.),
    dict(outlet_thickness_mm=3.), dict(side_inner_mm=12.5),
    dict(bend=dict(radius_mm=150, center_mm=(0., 0., 0.), clearance_mm=.25, pitches_mm=[45.])),
])
def test_split_needs_distinct_registered_roles_and_stock(changes):
    with pytest.raises(ValidationError):
        split(**changes)


def test_split_credits_only_coplanar_pairs_and_checks_shape_during_refill():
    work, parts = station()
    parts.update(old_exit=_box(-5, -4, -12, 12, -195, -116),
        support=_box(-9, -4, -16, 16, -145, -130), other=_box(-9, -4, -16, 16, -179, -164),
        drive=_box(-14, -12, -20, 20, -94, -42), left=_box(1, 3, -23, -11, -114, -26),
        right=_box(1, 3, 11, 23, -114, -26))
    q = split(bend=dict(radius_mm=150, center_mm=(0., 0., 0.), clearance_mm=.25, pitches_mm=[44.5]))
    report = trial_feed_line(q, work, lambda ref: parts[ref.file])
    s = report["split"]
    assert not s["issues"]
    assert s["legacy"]["lip_gaps_mm"]["R"] == 0
    assert s["full_travel_gap_lower_mm"]["LipR"] == pytest.approx(.6, abs=2e-6)
    assert report["pin_return"]["collision_upper_mm"] is not None
    checks = s["bearings"]
    assert not checks["Outlet/Brace"]["supported"] and not checks["Outlet/SecondBrace"]["supported"]
    assert checks["Outlet/Pair"]["supported"] and checks["Outlet/Pair"]["area_mm2"] == pytest.approx(960)
    assert not _paired_bearing(checks["Outlet/Brace"], dict(checks["Outlet/SecondBrace"], hull_yz_mm=[]))["supported"]
    assert not report["layout"]["excludes_neighbors"] and report["layout"]["solid_count"] == 20
    assert not report["production_release"] and report["step_log"]["vacated_slot"] == "Rear2"


def test_extended_guide_bounds_interior_contact_even_when_both_ends_clear():
    work = _box(0, 2, -3, 3, -4, 4)
    guide = _box(.5, 1, -1, 1, -23, -22)
    assert guide_gap(work, guide, 0) > 17
    assert guide_gap(work, guide, 50) == 0
