"""Transport a trial arc plate with a top-mounted rigid tool and withdraw after seating."""
import copy
import json

import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.arc_mate import TopHandling
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.arc_mate import design_arc_mate
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _write_step
from test_arc_mate import request, ref, source


def fixture(x=20., y=0., height=10.):
    return dict(basis="hypothetical rigid pickup", clearance_mm=.5, sides=["+X", "-X"],
                tools=dict(foot=dict(part=ref("foot"), pose=translate(x, y, height))),
                feet_mm2=dict(foot=55.))


def study(source, handling, *, stop=False, bridge=False):
    data = dict(fixed=source, foot=_write_step(_box(-5., 5., -3., 3., 0., 12.)))
    neighbors = {}
    if stop:
        # Above the naked plate, clear at both ends of the horizontal feed.
        data["stop"] = _write_step(_box(68., 71., -2., 0., 26., 29.))
        neighbors["stop"] = dict(part=ref("stop"), pose=translate(0., 0., 0.))
    if bridge:
        data["span"] = _write_step(_box(-90., 21., -1., 1., 22., 25.))
        handling["tools"]["span"] = dict(part=ref("span"), pose=translate(0., 0., 0.))
    q = request(side_entry_lift_mm=5., handling=handling, neighbors=neighbors)
    return design_arc_mate(q, lambda s: data[s.file])


def test_tool_envelope_changes_permitted_start_and_returns_on_same_line(source):
    report = study(source, fixture(), stop=True, bridge=True)
    row = report["candidates"]["base"]
    assert not row["issues"]
    entry = row["entry"]
    assert not entry["above_unproven"] and entry["clear_sides"] == ["-X"]
    assert entry["top_contact"]["contacts"]["foot"]["supported_mm2"] == pytest.approx(60.)
    east = entry["side_routes"]["+X"]
    assert east["reserve_mm"] > 0 and east["bottom_centers_mm"][0][0] > 71+90
    assert east["handling"]["travel"]["status"] == "blocked"
    west = entry["side_routes"]["-X"]
    assert west["handling"]["return_path"]["bottom_centers_mm"] == list(reversed(west["bottom_centers_mm"]))
    assert west["handling"]["return_path"]["horizontal_gap_lower_mm"] == pytest.approx(5.)
    assert not west["handling"]["grip_verified"] and not report["motion_authorized"]
    trial = report["trial"]
    assert set(trial["before_release"]["bounds_mm"]) == {"Base", "Plate", "Fixed_stop", "Tool_foot", "Tool_span"}
    assert "Tool_foot" not in trial["scene"]["bounds_mm"]
    assert "grip_load_and_loss" in report["pending"]
    json.dumps(report, allow_nan=False)


def test_no_silent_fallback_to_a_forbidden_direction_or_bare_plate(source):
    item = fixture()
    item["sides"] = ["+X"]
    report = study(source, item, stop=True)
    assert not report["trial"]
    assert "handling_unproven" in report["candidates"]["base"]["issues"]


@pytest.mark.parametrize("params,problem", [
    (dict(x=0.), "insufficient_top_land"),  # complete nominal footprint over the centre bore
    (dict(x=10.), "insufficient_top_land"),  # partial footprint
    (dict(x=28.), "insufficient_top_land"),  # bottom clears pilot but not major diameter + error
    (dict(height=10.05), "missing_contact"),
    (dict(height=9.99), "tool_below_top"),
])
def test_foot_support_is_not_inferred_from_approximate_distance(source, params, problem):
    item = fixture(**params)
    item["feet_mm2"]["foot"] = .5
    report = study(source, item)
    assert not report["trial"]
    assert problem+":foot" in report["candidates"]["base"]["entry"]["top_contact"]["issues"]


def test_no_overhead_blocker_still_honours_handling(source):
    report = study(source, fixture())
    assert report["trial"]
    assert report["candidates"]["base"]["entry"]["clear_sides"] == ["-X", "+X"]
    item = fixture()
    item["feet_mm2"]["foot"] = 61.
    assert not study(source, item)["trial"]


def test_input_contract():
    a = fixture()
    for change in [dict(feet_mm2={"other": 1.}), dict(sides=["+X", "+X"]),
                   dict(tools={**a["tools"], "Plate": copy.deepcopy(a["tools"]["foot"])})]:
        with pytest.raises(ValidationError):
            TopHandling.model_validate(a | change)
    for lift in (None, .5):
        with pytest.raises(ValidationError):
            request(handling=a, side_entry_lift_mm=lift)


def test_reference_and_pickup_both_reach_the_native_review(source):
    from cadmcp.adapters.solidworks.arc_mate_review import compile_review

    data = dict(fixed=source, foot=_write_step(_box(-5., 5., -3., 3., 0., 12.)))
    old = dict(basis="independent note and measured axes", thread="M8", center_tolerance_mm=.01,
               holes=[dict(name=name, center_mm=(x, -1.), pilot_mm=6.8) for name, x in (("L", -34.), ("R", 38.))])
    q = request(side_entry_lift_mm=5., handling=fixture(), reference_pattern=old)
    report = design_arc_mate(q, lambda s: data[s.file])
    arc = compile_review(q, report)
    assert arc.manifest["before_release_sha256"] == report["trial"]["before_release"]["sha256"]
    assert not arc.manifest["reference"]["interchangeability_verified"]
    assert not arc.manifest["reference"]["comparison"]["thread_matches"]
    assert any("禁止直接替换" in n for n in arc.stages[1][-1].args["expected_notes"])
