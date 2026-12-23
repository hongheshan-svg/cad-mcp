import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.thread_fit import ThreadFit, ThreadWall, screen_thread_fit, screen_thread_wall
import retired_entries as retired


def data(**changes):
    shared = dict(diameter_mm=16, pitch_mm=1.5, starts=1, hand="right")
    return dict(dict(external=dict(**shared, part_no="P1", basis="male drawing", full_form_mm=[.8, 8]),
                     internal=dict(**shared, part_no="R1", basis="female drawing", full_form_mm=[1.5, 6],
                                   specified_mate="P1"),
                     placement_basis="assembly", insertion_mm=[6.3, 6.8], stop_depth_mm=7.4,
                     required_overlap_mm=4, stop_reserve_mm=.6, flats_mm=[9, 17],
                     jaw_width_mm=8, jaw_clearance_mm=.8), **changes)


def evaluate(payload):
    return screen_thread_fit(ThreadFit.model_validate(payload))


def test_window_and_boundary_contact():
    result = evaluate(data())
    assert result["status"] == "axial_screen_passed"
    assert result["endpoint_overlap_mm"] == [4, 4.5]
    assert result["overlap_only_window_mm"] == [6.3, 10]
    assert result["stop_gap_mm"] == .6
    assert result["axial_window_mm"] == [6.3, 6.8]
    assert result["flats"] == dict(start_gap_mm=2.2, exposed_mm=8, jaw_margin_mm=0)
    assert result["production_release"] is False


def test_deeper_insertion_can_reduce_overlap_and_hide_flats():
    result = evaluate(data(stop_depth_mm=12, insertion_mm=[6.5, 10.5]))
    assert result["endpoint_overlap_mm"] == [4.2, 3.5]
    assert result["minimum_axial_overlap_mm"] == 3.5
    assert result["flats"]["exposed_mm"] == 6.5
    assert result["issues"] == ["insufficient_overlap", "jaw_axial_space"]


def test_tool_can_limit_the_window_even_when_stop_is_clear():
    result = evaluate(data(stop_depth_mm=14, jaw_clearance_mm=2.4))
    assert result["axial_window_mm"] == [6.3, 6.6]
    assert result["issues"] == ["jaw_axial_space"]
    result = evaluate(data(jaw_width_mm=8.01))
    assert result["axial_window_mm"] == []
    assert "no_axial_window" in result["issues"]
    assert evaluate(data(jaw_width_mm=None))["axial_window_mm"] is None


def test_impossible_window_and_overtravel():
    result = evaluate(data(insertion_mm=[6.3, 7.5], required_overlap_mm=5.1))
    assert result["overlap_only_window_mm"] == []
    assert result["stop_gap_mm"] == -.1
    assert "past_stop" in result["issues"]
    assert "stop_reserve" in result["issues"]
    assert "insufficient_overlap" in result["issues"]


@pytest.mark.parametrize("key,value", [("pitch_mm", 2), ("diameter_mm", 14), ("starts", 2), ("hand", "left")])
def test_mismatch_even_with_geometric_overlap(key, value):
    payload = data()
    payload["external"][key] = value
    assert evaluate(payload)["issues"] == [key + "_mismatch"]


def test_unchanged_pitch_does_not_resolve_old_mate_or_missing_evidence():
    payload = data(insertion_mm=[6.8, 6.8], required_overlap_mm=None, jaw_width_mm=None)
    payload["external"].update(part_no="P2", full_form_mm=None)
    result = evaluate(payload)
    assert result["issues"] == ["internal_mate_mismatch"]
    assert result["minimum_axial_overlap_mm"] is None
    assert result["pending"] == ["external_full_form", "insertion_tolerance", "required_overlap", "jaw_dimensions"]
    payload["internal"]["specified_mate"] = "P2"
    assert evaluate(payload)["status"] == "incomplete"


@pytest.mark.parametrize("change", [dict(insertion_mm=[7, 6]), dict(flats_mm=[7, 9]),
                                    dict(stop_depth_mm=5), dict(flats_mm=None), dict(jaw_width_mm=True),
                                    dict(stop_reserve_mm=-.1), dict(placement_basis=" ")])
def test_inconsistent_evidence(change):
    with pytest.raises(ValidationError):
        evaluate(data(**change))


def wall(*points):
    return dict(part_no="R1", basis="section B, rim 42", thread_depth_mm=7, break_depths_mm=list(points))


@pytest.mark.parametrize("points, status, bound", [
    ([1.5, 1.5, 10, 4.5, 6], "interrupted", 3),
    ([1.2], "interrupted", 5.8),
    ([7], "boundary", 7),
    ([8.5], "unresolved", 7),
])
def test_wall_bound(points, status, bound):
    result = screen_thread_wall(ThreadWall.model_validate(wall(*points)))
    assert result["longest_unbroken_upper_bound_mm"] == bound
    assert result["break_depths_mm"] == sorted(set(points))
    assert result["status"] == status
    assert not result["production_release"]


def test_break_inside_guaranteed_thread_withholds_windows():
    result = evaluate(data(internal_wall=wall(3, 5)))
    assert result["status"] == "conflict"
    assert result["issues"] == ["internal_form_interrupted", "overlap_exceeds_wall_bound"]
    for key in ("minimum_axial_overlap_mm", "endpoint_overlap_mm", "axial_window_mm", "overlap_only_window_mm"):
        assert result[key] is None
    assert result["stop_gap_mm"] == .6


def test_no_full_form_still_detects_impossible_target():
    payload = data(internal_wall=wall(3, 6))
    payload["internal"]["full_form_mm"] = None
    assert evaluate(payload)["issues"] == ["overlap_exceeds_wall_bound"]


def test_wall_evidence_does_not_certify_continuity():
    result = evaluate(data(internal_wall=wall(6)))
    assert "internal_form_boundary" in result["pending"]
    assert result["axial_window_mm"] is None
    result = evaluate(data(internal_wall=wall(6.2)))
    assert result["status"] == "incomplete"
    assert result["axial_window_mm"] == [6.3, 6.8]
    assert result["pending"] == ["interruption_extent"]
    result = evaluate(data(internal_wall=dict(wall(8), thread_depth_mm=5.9)))
    assert "internal_form_past_thread_depth" in result["issues"]
    assert result["axial_window_mm"] is None


@pytest.mark.parametrize("evidence", [wall(), wall(0), wall(True), wall(float("nan")),
                                      dict(wall(3), basis=" "), dict(wall(3), part_no="R2")])
def test_wall_requires_matched_evidence(evidence):
    with pytest.raises(ValidationError):
        evaluate(data(internal_wall=evidence))


def test_mcp(svc):
    server = retired.init(svc)

    async def run():
        tool = next(t for t in await server.list_tools() if t.name == "cad_screen_thread_fit")
        assert tool.annotations.read_only_hint
        result = await server.call_tool(tool.name, {"request": data(insertion_mm=[0, 1])})
        assert "no_overlap" in result.structured_content["issues"]
        result = await server.call_tool("cad_screen_thread_wall", {"request": wall(4.3, 9)})
        assert result.structured_content["first_break_margin_mm"] == -2.7
        result = await server.call_tool(tool.name, {"request": data(internal_wall=wall(4.3, 9))})
        assert result.structured_content["issues"] == ["internal_form_interrupted"]

    anyio.run(run)


def relief(**changes):
    return dict(part_no="R1", basis="section", bands=[
        dict(diameter_mm=14.2, length_mm=6.8),
        dict(diameter_mm=16.4, length_mm=.6),
        dict(diameter_mm=13, length_mm=1.5)],
        external_major_max_mm=16, required_width_mm=.6, radial_reserve_mm=.2) | changes


def test_nominal_relief_is_not_limit_evidence():
    result = evaluate(data(internal_relief=relief()))
    assert result["pending"] == ["relief_tolerances"]
    assert result["internal_relief"]["radial_gap_mm"] == .2
    assert result["internal_relief"]["shoulder_gap_mm"] == .6
    assert result["internal_relief"]["tip_to_relief_mm"] == 0
    result = evaluate(data(internal_relief=relief(), insertion_mm=[6.8, 7.4], stop_reserve_mm=0))
    assert result["internal_relief"]["relief_entry_mm"] == .6
    assert "shoulder_contact" in result["pending"]
    result = evaluate(data(internal_relief=relief(dimensions="limits")))
    assert result["status"] == "axial_screen_passed"
    assert not result["production_release"]


def test_relief_intrusion_invalidates_thread_window():
    payload = data(internal_relief=relief())
    payload["internal"]["full_form_mm"] = [1.5, 6.81]
    result = evaluate(payload)
    assert "internal_form_in_relief" in result["issues"]
    assert result["axial_window_mm"] is None and result["endpoint_overlap_mm"] is None
    result = evaluate(data(internal_relief=relief(), stop_depth_mm=7.5, insertion_mm=[7.4, 7.5]))
    assert "stop_past_shoulder" in result["issues"]
    assert result["internal_relief"]["shoulder_gap_mm"] == -.1
    assert result["axial_window_mm"] is None


def test_relief_clearance_and_width_are_independent():
    result = evaluate(data(internal_relief=relief(required_width_mm=.61, radial_reserve_mm=.201)))
    assert set(result["issues"]) == {"relief_width", "relief_radial_space"}
    result = evaluate(data(internal_relief=relief(external_major_max_mm=16.4, radial_reserve_mm=0)))
    assert "relief_radial_space" in result["issues"]
    payload = data(internal_relief=relief(required_width_mm=None, radial_reserve_mm=None),
                   required_overlap_mm=6.81)
    del payload["internal"]["full_form_mm"]
    result = evaluate(payload)
    assert "overlap_exceeds_pilot" in result["issues"]
    assert {"relief_width_requirement", "relief_radial_requirement"} <= set(result["pending"])


def test_relief_source_and_section_must_match():
    with pytest.raises(ValidationError, match="different internal"):
        evaluate(data(internal_relief=relief(part_no="P1")))
    for idx, diameter in enumerate([16, 14, 16]):
        section = relief()
        section["bands"][idx]["diameter_mm"] = diameter
        with pytest.raises(ValidationError, match="blocking shoulder"):
            evaluate(data(internal_relief=section))
