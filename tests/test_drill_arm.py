import math
from itertools import product

import pytest

from cadmcp.drill_route import DrillRoute
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_fixture import layout, loaded, screen
from test_drill_route import bound


def option(**changes):
    row = layout()
    cylinder = dict(reference="candidate", bore_mm=10, rod_mm=4, command_mpa=[.1, .6],
                    increment_mpa=.005, pressure_error_mpa=.003, back_mpa=[.002, .004],
                    friction_abs_n=.2, moving_weight_n=[1, 1.2], return_min_mpa=.35,
                    return_back_max_mpa=.02, return_reserve_n=4, usable_stroke_mm=9,
                    guide_moment_limit_nmm=1400, extra_moment_abs_nmm=15)
    cylinder.update(changes.pop("drive", {}))
    row["arm"] = dict(basis="example", cylinder=cylinder, width_mm=8, thickness_mm=4, material="AL6061",
                      root_gap_mm=2.5, mount_length_mm=21, hole_pitch_mm=10, hole_diameter_mm=3.2,
                      nose_mm=4.5, tip_height_mm=3.5, loss_mm=.1, min_web_mm=1.5,
                      elastic_modulus_mpa=69000, bending_allow_mpa=65, shear_allow_mpa=25,
                      deflection_allow_mm=.08, lift_required_mm=8) | changes
    for k, x in (("L", -5.5), ("R", 7)):
        row["contacts"]["clamps"][k]["center_mm"][1] = -8.5
        row["bounds"][k] = bound(x-5, -42.5, x+5, -3.5, 8)
        row["bounds"]["Drive_"+k] = bound(x-5, -44, x+5, -18.2, 45)
    return row


def design(*, draw=False, **rows):
    req = loaded(rows or dict(a=option()), clamp_error_n=1)
    if draw:
        trial = dict(workpiece=dict(file="TestBlock.SLDPRT", sha256="a"*64), part_no="A2", revision="T2",
                     gauge_number_prefix="A1", pad_height_mm=4, tip_height_mm=3.5)
        req = DrillRoute(**(req.model_dump() | dict(fixture_drawing=trial)))
    return req


def test_guided_arm_envelope_and_independent_cylinder_endpoints():
    req = design()
    r = screen(req)
    assert r["comparison"]["preferred"] == ["a"]
    fixture = r["setups"]["a"]["fixture"]
    arm = fixture["arm"]
    t = arm["trial"]
    target = t["command_n"]
    assert target == fixture["trial_per_clamp_n"] and target in arm["feasible_commands_n"]
    drive = req.setups["a"].arm.cylinder
    valid = []
    for i in range(20, 121):
        p = i*.005
        forces = [math.pi*((p+dp)*25-back*21)+weight+friction
                  for dp, back, weight, friction in product([-.003, .003], [.002, .004], [1, 1.2], [-.2, .2])]
        if target-1 <= min(forces) and max(forces) <= target+1:
            valid.append(p)
        if math.isclose(p, t["trial_mpa"]):
            assert t["force_n"] == pytest.approx([min(forces), max(forces)])
    assert t["pressure_grid_mpa"] == pytest.approx([min(valid), max(valid)])
    assert arm["return_available_n"] == pytest.approx(math.pi*(21*.35-25*.02)-1.4)
    section = t["section"]
    expected = {"bending": 3.9*math.sqrt(section["bending_mpa"]/65),
                "shear": 3.9*section["shear_mpa"]/25,
                "bending_deflection": 3.9*(section["bending_deflection_mm"]/.08)**(1/3)}
    assert section["governing"] == max(expected, key=expected.get)
    assert section["min_nominal_thickness_mm"] == pytest.approx(.1+max(expected.values()))
    assert section["bending_mpa"] == pytest.approx(6*(target+2.2)*15.6/(7.9*3.9**2))
    assert section["bending_deflection_mm"] == pytest.approx(4*(target+2.2)*15.6**3/(69000*7.9*3.9**3))
    assert t["guide_moment_nmm"] == pytest.approx((target+1)*21.6+15)
    assert t["required_stroke_mm"] < drive.usable_stroke_mm and not arm["production_release"]


def test_feasible_arm_retains_first_excluded_force_and_cause():
    baseline = screen(design())["setups"]["a"]["fixture"]["arm"]
    low, high = baseline["feasible_commands_n"][:2]
    limit = ((low+high)/2+1)*21.6+15
    row = option(drive=dict(guide_moment_limit_nmm=limit))
    arm = screen(design(a=row))["setups"]["a"]["fixture"]["arm"]
    assert arm["feasible_commands_n"] == [low]
    assert arm["first_limit"]["issues"] == ["guide_moment"]
    assert arm["first_limit"]["trial"]["command_n"] == high


@pytest.mark.parametrize(("changes", "status", "reason"), [
    (dict(drive=dict(pressure_error_mpa=.03)), "pressure_conflict", None),
    (dict(drive=dict(return_min_mpa=.04)), "return_force_conflict", None),
    (dict(drive=dict(usable_stroke_mm=8)), "arm_limit_conflict", "stroke"),
    (dict(drive=dict(guide_moment_limit_nmm=100)), "arm_limit_conflict", "guide_moment"),
    (dict(thickness_mm=1), "arm_limit_conflict", "bending"),
    (dict(deflection_allow_mm=.0001), "arm_limit_conflict", "bending_deflection"),
    (dict(shear_allow_mpa=.1), "arm_limit_conflict", "shear"),
    (dict(hole_pitch_mm=17), "arm_geometry_conflict", None),
    (dict(drive=dict(moving_weight_n=[.001, .002])), "moving_weight_conflict", None),
])
def test_arm_limit_precedes_risk_and_cost(changes, status, reason):
    cheap = option(**changes)
    cheap.update(residual_risk=0, total_cost_minor=1)
    r = screen(design(cheap=cheap, other=option()))
    assert r["comparison"]["preferred"] == ["other"]
    bad = r["setups"]["cheap"]
    assert bad["status"] == "fixture_conflict" and "visits" not in bad
    assert bad["fixture"]["status"] == status
    if reason:
        assert reason in bad["fixture"]["arm"]["issues"]
    assert "fixture_trial" not in screen(design(draw=True, cheap=cheap))


def test_closed_arm_drawing_matches_model_and_mount_geometry():
    r = screen(design(draw=True))
    spec = r["fixture_trial"]
    arm = resolve_part(PartSpec(**spec["parts"][-1]))
    sheet = DrawingSpec(**spec["arm_drawing"])
    assert arm.part_no == "A2-Arm" and sheet.model == arm.name
    assert sheet.title_block["designer"] == "AI" and sheet.title_block["Quantity"] == "2"
    assert {p["part_no"] for p in spec["parts"][:-1]} == {"A1-Pad1", "A1-Tip1"}
    assert len(spec["gauge_drawings"]) == 2 and arm.holes[0].through
    result = r["setups"]["a"]["fixture"]["arm"]
    assert result["length_mm"] == 36.5
    assert result["arm_mass_kg"] == pytest.approx(4*(8*36.5-2*math.pi*1.6**2)*2700e-9)
    asm = AssemblySpec(**spec["assembly"])
    offsets = [c.place.offset for c in asm.components if c.source == "part:FixtureArm"]
    assert len(offsets) == 2 and {o[0] for o in offsets} == {-5.5, 7}
    for x, y, z in offsets:
        assert z == 17 and y+arm.bbox.ymin == -40.5 and y+arm.bbox.ymax == -4
        assert sorted(y+i.xyz[1] for i in arm.holes[0].instances) == [-35, -25]


def test_scope_geometry_and_volumes_cannot_be_omitted():
    with pytest.raises(ValueError, match="every setup"):
        design(a=option(), b=layout())
    with pytest.raises(ValueError, match="tip height"):
        design(draw=True, a=option(tip_height_mm=2))
    with pytest.raises(ValueError, match="rod diameter"):
        design(a=option(drive=dict(rod_mm=12)))
    for key in ("L", "Drive_L"):
        row = option()
        row["bounds"][key]["low_mm"][1] = -38
        with pytest.raises(ValueError, match="include"):
            screen(design(a=row))
    row = option()
    row["bounds"]["L"]["high_mm"][1] = -1
    assert screen(design(a=row))["setups"]["a"]["status"] == "feed_conflict"
    row = option()
    row["bounds"]["Drive_L"]["high_mm"][1] = -15.5
    assert screen(design(a=row))["setups"]["a"]["fixture"]["status"] == "drive_stock_conflict"
