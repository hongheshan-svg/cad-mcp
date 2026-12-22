"""Two radial fits, a retaining screw and a separate, untrusted reference."""
import hashlib
import json

import pytest

from cadmcp.pivot_joint import PivotJoint, size_pivot


def option(length=12, screw=16, depth=None, diameter=None):
    return dict(length_mm=length, head_depth_mm=depth, diameter_mm=diameter, screw_length_mm=screw)


def request(**changes):
    return PivotJoint.model_validate(dict(
        source=dict(file="base.step", sha256="a"*64), pivot_mm=[3, -5], span_mm=[-9, 9], guide_basic_mm=40,
        guide_limits_mm=[40.02, 40.05], guide_axial_loss_mm=.1, basis="synthetic pairing",
        recorded_screw=dict(thread="M6", length_mm=16, basis="unverified assembly"),
        socket=dict(thread="M8", pilot_mm=6.8, diameter_mm=40, limits_mm=[40.04, 40.06], depth_mm=5,
                    depth_pm_mm=.05, chamfer_mm=1, edge_loss_mm=1.1, thickness_mm=20, thickness_pm_mm=.1,
                    coupon_diameter_mm=50),
        screw=dict(thread="M8", head_diameter_mm=[12.8, 13], head_height_mm=8.1, length_pm_mm=.2,
                   bore_mm=8.4, counterbore_mm=14, holes_pm_mm=.05, hole_error_mm=.04, min_head_land_mm=1.5,
                   min_head_recess_mm=.25, thread_loss_mm=1, min_engagement_mm=10, min_tip_gap_mm=1),
        diameter_pm_mm=.01, diameter_grid_mm=.01, length_pm_mm=.05, head_depth_pm_mm=.1, head_depth_grid_mm=.1,
        chamfer_mm=1, chamfer_max_mm=1.05, radial_error_mm=.01, min_radial_clearance_mm=.01,
        max_center_motion_mm=.12, min_guide_land_mm=4.5, min_socket_land_mm=2.5, min_floor_mm=3, min_wall_mm=3,
        min_bottom_gap_mm=2, side_lift_mm=10, lift_clearance_mm=1, options={"new": option()},
        part_no="T001", material="45#", revision="A") | changes)


def solve(**kwargs):
    return size_pivot(request(**kwargs), dict(diameter_mm=40., top_chamfer_mm=1., usable_length_mm=17.))


def test_limit_stack_and_independent_history():
    result = solve()
    assert result["trial_key"] == "new"
    assert result["recorded_screw"]["pilot_minus_major_mm"] == .8
    assert result["recorded_screw"]["thread_mismatch"] and not result["recorded_screw"]["adopted"]
    assert not any(result[k] for k in ("purchase_authorized", "production_release", "motion_authorized"))
    assert result["window"]["center_interval_mm"] == [39.955, 39.97]
    assert result["window"]["grid_count"] == 2
    row = result["candidates"]["new"]
    assert row["diameter_mm"] == 39.96 and row["head_depth_mm"] == 8.5
    assert row["head_depth_interval_mm"] == [8.45, 8.85]
    assert row["center_motion_upper_mm"] == pytest.approx(.115)
    assert row["floor_mm"] == pytest.approx([3.35, 3.65])
    for k, target in dict(guide_gap=.015, socket_gap=.025, guide_land=4.75, socket_land=2.8,
                          engagement=11.15, tip_gap=2., head_recess=.3, side_feed=2.9).items():
        assert row["lower_mm"][k] == pytest.approx(target)


@pytest.mark.parametrize("choice,issue", [
    (option(depth=8), "head_recess"), (option(screw=12, depth=8.5), "engagement"),
    (option(screw=20, depth=8.5), "tip_gap"), (option(length=16, depth=8.5), "side_feed"),
    (option(length=10, depth=8.5), "guide_land"), (option(screw=12), "empty_head_depth_window"),
    (option(diameter=40), "guide_gap"), (option(diameter=39.94), "center_motion"),
])
def test_screen_invalid_selection(choice, issue):
    result = solve(options={"ok": option(), "bad": choice}, trial_key="bad")
    assert result["trial_key"] is None and issue in result["candidates"]["bad"]["issues"]


def test_no_silent_ranking_or_grid_rounding():
    assert solve(options={"a": option(), "b": option(depth=8.6)})["trial_key"] is None
    assert solve(diameter_grid_mm=.1)["window"]["grid_count"] == 0
    assert solve(max_center_motion_mm=.09)["geometric_candidates"] == []
    assert not solve(head_depth_grid_mm=1)["geometric_candidates"]
    with pytest.raises(ValueError, match="nominal diameter"):
        solve(guide_basic_mm=41)
    for fields in (dict(thread="M6"), dict(pilot_mm=7)):
        with pytest.raises(ValueError, match="pilot mismatch"):
            solve(socket=request().socket.model_dump() | fields)


def test_only_pivot_activity_requests_the_register():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    library = Library.default()
    workflow = plan_workflow([], library, activities=["pivot-joint"])
    assert "slot-adjustment#双孔定心与中心紧固" in workflow["topics"]
    assert "cad_design_pivot_joint" in workflow["activities"]["suggested_tools"]
    other = plan_workflow([], library, activities=["arc-slot"])
    assert "cad_design_pivot_joint" not in other["activities"]["suggested_tools"]


def test_original_profile_change_and_cli(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from test_pivot_bore import blank
    from cadmcp.gateway import server, turned_review
    from cadmcp.learn.step_pair import _write_step
    from cadmcp.learn.pivot_trial import trial_pin
    from cadmcp.learn.pivot_joint import design_pivot_joint

    def save(name, shape):
        path = tmp_path/name
        data = _write_step(shape)
        path.write_bytes(data)
        return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())

    base = save("base.step", blank())
    ref = dict(source=save("old.step", trial_pin(40, 12, 8.4, 14, 8, 1)), axis="Z", counterbore_at="min",
               diameter_mm=40, head_depth_mm=8, basis="test")
    q = request(source=base, reference=ref)
    path = tmp_path/"request.json"
    path.write_text(q.model_dump_json(), "utf8")
    monkeypatch.setattr(turned_review, "require", lambda: None)
    monkeypatch.setattr(server, "_svc", None)
    result = turned_review.run_review(path, tmp_path, "pivot", False)
    assert result["ok"] and not result["executed"] and result["replay_difference"]["same_solid"]
    log = result["changes"]
    assert log["baseline"]["same_solid"] and not log["rework_authorized"]
    assert log["net"]["removed"]["count"] == 2 and log["net"]["added"]["count"] == 0
    assert log["net"]["removed"]["volume_mm3"] == pytest.approx(79.278719)
    assert len(log["steps"]) == 2
    json.dumps(result, allow_nan=False)
    q = request(source=base, reference=ref | dict(counterbore_at="max"))
    with pytest.raises(ValueError, match="registered profile"):
        design_pivot_joint(q, lambda source: (tmp_path/source.file).read_bytes())
    path.write_text(request(source=base, max_center_motion_mm=.09).model_dump_json(), "utf8")
    assert turned_review.run_review(path, tmp_path, "pivot", True)["stage"] == "design_withheld"
    path.write_text(request(source=base | dict(sha256="0"*64)).model_dump_json(), "utf8")
    assert not turned_review.run_review(path, tmp_path, "pivot", False)["ok"]
