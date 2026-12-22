"""Radial slide interfaces use measured hole geometry, not catalogue names."""
from copy import deepcopy
from fractions import Fraction
from types import SimpleNamespace

import pytest

from cadmcp.grip_drive import GripStudy
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.jaw_bridge import JawBridge, _reference_plate, plan_bridge
from cadmcp.radial_guide import RadialGuide, adapt_slide, place_rail, verify_guide_trial
from test_grip_drive import bridge_fixture, option, request
from test_rest_slide import solids, source


def setup_guide(solids, **changes):
    req = RadialGuide(candidate="a", basis="trial", bore_mm=3, hole_clearance_mm=.35,
                      end_gap_mm=5, increment_mm=.5, rail=source("Rail", "a"), block=source("Block", "b"))
    b = bridge_fixture(open_row_radius_mm=60, pad_pitch_mm=20, pad_setback_mm=5.5, pad_bore_mm=4.5,
                       pad_head_radius_mm=4.5, wall_mm=2, radial_limit_mm=158, thickness_mm=8)
    model = GripStudy(**(request() | dict(candidates={"a": option(bridge=b, installed_opening_mm=None)})))
    pair = dict(zip(("block", "rail"), solids, strict=True))
    b, report = adapt_slide(req, model, pair)
    b = JawBridge(**(b.model_dump() | changes))
    bridge = plan_bridge(b, Fraction(289), Fraction(9), Fraction(10))[0]
    return req, b, report, bridge, pair


def test_registered_mount_replaces_pattern_and_preserves_outer_pad(solids):
    req, b, guide, bridge, pair = setup_guide(solids)
    assert guide["refit_required"] and (b.drive_pitch_mm, b.drive_rows_mm) == (20, 15)
    assert bridge["mount"]["row_shift_mm"] == 3.75
    assert bridge["length_mm"] == 110.5
    part = resolve_part(PartSpec(**bridge["trial_job"]["part"]))
    assert len(part.holes) == 2
    place_rail(req, b, guide, bridge, pair, _reference_plate(b, bridge))
    assert not guide["issues"] and not guide["thread_verified"]
    assert guide["plate_check"]["axes_mm"] == [[-10, -48.75], [-10, -33.75], [10, -48.75], [10, -33.75]]
    assert len(guide["samples"]) == 5 and not guide["continuous_motion_verified"]
    assert guide["inner_end_mm"] == 8 and min(guide["end_gaps_mm"]) >= 5
    assert guide["plate_check"]["gap_mm"] == 0
    assert not any(s["overlap_mm3"] for s in guide["samples"])


@pytest.mark.parametrize("bad, reason", [
    (dict(open_row_radius_mm=39), "adjacent_block"),
    (dict(drill_mm=3.3), "pilot_clearance"),
    (dict(stroke_upper_mm=38), "rail_window"),
    (dict(radial_limit_mm=70), "block_radius"),
])
def test_reject_guide_mismatch(solids, bad, reason):
    req, b, guide, bridge, pair = setup_guide(solids, **bad)
    place_rail(req, b, guide, bridge, pair)
    assert reason in guide["issues"]


def test_disconnected_block_does_not_pass_for_zero_overlap(solids):
    from cadmcp.learn.step_pair import _mounted

    req, b, guide, bridge, pair = setup_guide(solids)
    pair["rail"] = _mounted(pair["rail"], [[1, 0, 0, 0], [0, 1, 0, -1], [0, 0, 1, 0]])
    place_rail(req, b, guide, bridge, pair)
    assert "guide_contact" in guide["issues"]


def test_readback_requires_complete_digest_configuration_pose_and_exact_check():
    from cadmcp.ir.assembly_resolve import translate

    root, child = "Trial.SLDASM", "Rail.SLDPRT"
    files = {root: "d"*64, child: "e"*64}
    record = SimpleNamespace(configuration="Default", assembly_sha256=files[root])
    component = dict(path=["Rail-1"], definition=child+"|C")
    pose = dict(ok=True, configuration="Default", suppressed=[], native_sha256=files,
                native=[dict(path=[], definition=root+"|Default"), component],
                locations=[dict(component, matrix_mm=translate(2, 3, 4))])
    check = dict(ok=True, method="exact", count=0, interferences=[], unconfirmed_interferences=[],
                 file=root, references=[child], native_sha256=files)
    plan = dict(files={child: dict(sha256=files[child], configuration="C")},
                assembly=dict(components=[dict(id="Guide", source="file:"+child,
                              place=dict(rotate=[0, 0, 0], offset=[2, 3, 4]))]))
    second = dict(component, path=["Rail-2"])
    pose["native"].append(second)
    pose["locations"].append(dict(second, matrix_mm=translate(5, 6, 7)))
    plan["assembly"]["components"].append(dict(id="Second", source="file:"+child,
                                             place=dict(rotate=[0, 0, 0], offset=[5, 6, 7])))
    assert verify_guide_trial(plan, record, pose, check)["matched"]
    for changes in (dict(method="bbox"), dict(count=1), dict(unconfirmed_interferences=[{}]),
                    dict(references=[]), dict(native_sha256={})):
        with pytest.raises(ValueError):
            verify_guide_trial(plan, record, pose, check | changes)
    other = deepcopy(pose)
    other["locations"][0]["matrix_mm"][0][3] += .01
    with pytest.raises(ValueError):
        verify_guide_trial(plan, record, other, check)
    plan["files"][child]["configuration"] = "B"
    with pytest.raises(ValueError):
        verify_guide_trial(plan, record, pose, check)
