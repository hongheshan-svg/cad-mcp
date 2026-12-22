from types import SimpleNamespace

import pytest

from cadmcp.guide_mount import GuideMount, _layout


def mount_inputs():
    screws = dict(
        basis="trial", prefix="Check", gauge_material="S45C", gauge_density_kg_m3=7850,
        thread_depth_error_mm=.1, pilot_depth_error_mm=.1, grip_error_mm=.1, tap_entry_loss_mm=.8, tap_end_loss_mm=.8,
        major_mm=5, pitch_mm=.8, head_diameter_mm=8.5, head_height_mm=5, radial_allowance_mm=.04,
        recess_allowance_mm=.1, min_tip_reserve_mm=.5, min_overlap_mm=6, min_web_mm=3, min_head_cover_mm=.2,
        options=[dict(code=f"M5x{n}", length_mm=n, length_error_mm=.2, full_start_mm=.8, tip_loss_mm=.8, root_mm=5.4)
                 for n in (16, 20, 25)])
    return dict(basis="trial", base_part_no="B", assembly_part_no="Set", base_material="AL6061",
                base_length_mm=100, base_width_mm=66, base_thicknesses_mm=[22, 18, 20],
                pitch_x_mm=54, pitch_y_mm=37, max_outside_mm=55, side_increment_mm=.5, min_wall_mm=3,
                wall_loss_mm=.15, thread="M5", thread_depth_mm=11.5, pilot_depth_mm=14, drill_point_angle_deg=118,
                screws=screws)


def layout(**changes):
    trial = SimpleNamespace(side_mm=9, floor_mm=6, depth_mm=11, width_deviation_mm=.05, length_mm=80)
    return _layout(GuideMount(**{**mount_inputs(), **changes}), trial, 19.4)


def test_stock_and_head_limits():
    result, sites = layout()
    assert not result["issues"] and len(sites) == 4 and result["outside_mm"] == 53.4
    assert result["side_mm"] == 17 and result["base_thickness_mm"] == 20
    assert [s["fits"] for s in result["stocks"]] == [False, True, True]
    screen = result["screw_screen"]
    assert screen["selected"] == 1
    assert screen["options"][1]["fillet_radial_mm"] == .01
    assert screen["options"][0]["failures"] == ["insufficient_overlap"] and screen["options"][2]["failures"]
    screws = mount_inputs()["screws"]
    screws["options"][1]["root_mm"] = 5.42
    failed, _ = layout(screws=screws)
    assert failed["issues"] == ["screw_fit"]
    assert failed["screw_screen"]["options"][1]["failures"] == ["fillet_radial_mm"]
    screws["options"][1].pop("root_mm")
    with pytest.raises(ValueError, match="fillet"):
        layout(screws=screws)
    with pytest.raises(ValueError, match="family"):
        layout(thread="M6")


@pytest.mark.parametrize("changes, issue", [
    (dict(base_thicknesses_mm=[18]), "bottom"), (dict(pitch_y_mm=34), "channel"),
    (dict(max_outside_mm=53), "outside"), (dict(pitch_x_mm=68), "end"),
    (dict(base_thicknesses_mm=[20], drill_point_angle_deg=60), "bottom"),
])
def test_no_joint_if_interface_conflicts(changes, issue):
    result, sites = layout(**changes)
    assert issue in result["issues"] and not sites
