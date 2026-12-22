import math

import pytest

from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_arm import design, option, screen


def mounted(**updates):
    screw = dict(code="trial", length_mm=9, length_error_mm=.1, full_start_mm=2,
                 tip_loss_mm=.4, root_mm=3.1)
    screw.update(updates.pop("screw", {}))
    process = dict(name="mock", basis="trial process", installed_min_N=500, installed_max_N=700,
                   loss_max_N=50, gain_max_N=20, friction_min=.2, screw_allowable_N=1600,
                   thread_allowable_N=1300, required_overlap_mm=3.5, seat_allowable_N=1200)
    process.update(updates.pop("process", {}))
    mount = dict(basis="sample pair", material="AL6061", seat_height_mm=11, thread="M3",
                 thread_depth_mm=6, thread_depth_error_mm=.1, pilot_depth_mm=8, pilot_depth_error_mm=.1,
                 pilot_diameter_error_mm=.05, point_angle_deg=118, point_angle_error_deg=2,
                 tap_entry_loss_mm=.4, tap_end_loss_mm=.4, min_tap_clearance_mm=1.5,
                 screw=screw, screw_mass_max_kg=.003, head_diameter_mm=5.5, head_height_max_mm=3.1,
                 grip_error_mm=.1, radial_allowance_mm=.05, min_tip_reserve_mm=.4, min_web_mm=1,
                 min_overlap_mm=3.5, tool_radius_mm=4, removal_room_mm=17,
                 opening_factor=1.2, extra_opening_n=12, transverse_n=30, residual_min_n=80,
                 process=process)
    mount.update(updates)
    return option(mount=mount, hole_diameter_mm=3.4)


def test_mount_limits_use_same_force_and_actual_attachment_coordinates():
    r = screen(design(draw=True, a=mounted()))
    fixture = r["setups"]["a"]["fixture"]
    arm = fixture["arm"]
    m = arm["mount"]
    assert m["issues"] == [] and not m["production_release"]
    assert m["floor_min_mm"] == pytest.approx(10.9-8.1-1.275/math.tan(math.radians(58)))
    assert m["min_pilot_depth_mm"] == 7.7 and m["depth_window_exists"]
    assert m["screw"]["overlap_mm"] == pytest.approx(8.9-4.1-.4-.4)
    assert m["screw"]["thread_reserve_mm"] == pytest.approx(5.9-(9.1-3.9))
    peak = fixture["trial_per_clamp_n"]+1
    # Moment equilibrium about the rear screw with a shortened lever arm.
    opening = (peak*(21.6+9.9/2)+15)/9.9*1.2+12
    check = arm["trial"]["mount_window"]
    assert check["opening_n"] == pytest.approx(opening)
    assert check["required_min_N"] == pytest.approx(50+opening+150)
    assert check["allowed_max_N"] == pytest.approx(1200-20-opening)
    assert check["retention_status"] == "unknown" and "mount_joint" in r["pending"]
    t = r["fixture_trial"]
    a, b = (resolve_part(PartSpec(**s)) for s in t["parts"][-2:])
    drawing = DrawingSpec(**t["seat_drawing"])
    assert b.part_no == "A2-Seat" and drawing.model == b.name
    assert drawing.title_block["Quantity"] == "2" and drawing.title_block["designer"] == "AI"
    assert b.holes[0].drill_point_depth > 0 and not b.holes[0].through
    assert b.holes[0].callout.count("±0.1") == 2
    assembly = AssemblySpec(**t["assembly"])
    def faces(model, bottom):
        return sorted((x+hole.xyz[0], y+hole.xyz[1], z+(0 if bottom else hole.xyz[2]))
                      for c in assembly.components if c.source == "part:"+model.name
                      for x, y, z in [c.place.offset] for hole in model.holes[0].instances)
    assert faces(a, True) == faces(b, False) == [(x, y, 17) for x in (-5.5, 7) for y in (-35, -25)]
    assert sorted(site.entry_mm for site in assembly.mounting_sites) == faces(b, False)
    for site in assembly.mounting_sites:
        assert site.tap[-1] == site.plate[-1] and site.inward == (0, 0, -1)
        assert site.drill_diameter_mm == b.holes[0].drill and site.drill_depth_mm == 8
        assert site.hole_type == "plain" and site.clearance_diameter_mm == 3.4 and site.web_mm == 4


@pytest.mark.parametrize(("updates","issue"), [
    (dict(screw=dict(length_mm=8)), "insufficient_overlap"),
    (dict(screw=dict(length_mm=10)), "thread_reserve"),
    (dict(screw=dict(root_mm=3.3)), "root_clearance"),
    (dict(pilot_depth_mm=7.69), "tap_clearance"),
    (dict(seat_height_mm=9), "pilot_floor"),
    (dict(head_diameter_mm=8), "head_edge"),
    (dict(tool_radius_mm=7.2), "adjacent_head_or_tool"),
    (dict(removal_room_mm=12.1), "straight_removal"),
    (dict(screw_mass_max_kg=.1), "moving_weight"),
    (dict(process=dict(retention_status="failed")), "mount_preload"),
    (dict(process=dict(screw_allowable_N=710)), "mount_preload"),
    (dict(process=dict(required_overlap_mm=4.9)), "mount_preload"),
    (dict(transverse_n=100), "mount_preload"),
])
def test_mount_rejects_cheaper_unusable_setup(updates, issue):
    cheap = mounted(**updates)
    cheap.update(total_cost_minor=1, residual_risk=0)
    r = screen(design(bad=cheap, good=mounted()))
    assert r["comparison"]["preferred"] == ["good"]
    row = r["setups"]["bad"]
    assert row["status"] == "fixture_conflict" and "visits" not in row
    arm = row["fixture"]["arm"]
    assert issue in (arm["mount"]["issues"] or arm["issues"])


def test_connection_can_truncate_the_force_grid():
    initial = screen(design(a=mounted()))["setups"]["a"]["fixture"]["arm"]
    first, second = initial["feasible_commands_n"][:2]
    peak = (first+second)/2+1
    low = 50+150+12+1.2*((peak*21.6+15)/9.9+peak/2)
    limited = mounted(process=dict(installed_min_N=low))
    r = screen(design(a=limited))["setups"]["a"]["fixture"]["arm"]
    assert r["feasible_commands_n"] == [first]
    assert r["first_limit"]["trial"]["command_n"] == second
    assert r["first_limit"]["trial"]["mount_window"]["cases"][0]["failures"] == ["slip"]


def test_mount_requires_consistent_inputs():
    with pytest.raises(ValueError, match="attachments"):
        design(a=mounted(), b=option())
    row = mounted()
    row["arm"]["hole_diameter_mm"] = 3.2
    with pytest.raises(ValueError, match="clearance"):
        screen(design(a=row))
    with pytest.raises(ValueError, match="grip error"):
        screen(design(a=mounted(grip_error_mm=0)))
