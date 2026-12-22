import math

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.radial_pockets import RadialPocketStudy, plan_radial_pockets


def section(inner, width, web):
    return dict(inner_mm=inner, outer_mm=165, inner_width_mm=width, outer_width_mm=48, web_mm=web)


def study():
    return dict(plate_mm=12, count=4, density_kg_m3=2700, basis="strip comparison",
                baseline=section(70, 26, 4), min_extra_removed_kg_m2=.000030,
                max_radial_ratio=.4, max_transverse_ratio=.8,
                options=[section(86, 43, 4.5), section(88, 45, 4.5), section(86, 30, 4.5),
                         section(70, 26, 4)])


def test_rectangle_parallel_axis_and_normalized_deflection():
    raw = study()
    raw.update(baseline=section(95, 48, 4), count=1)
    b = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["baseline"]
    mass = 2700*.070*.048*.008
    assert b["removed_kg_m2"] == pytest.approx(mass*(.130**2 + (.070**2+.048**2)/12))
    assert b["radial_normalized_mm"] == pytest.approx(5*70**4/(384*(4**3/12)))


def test_round_rectangle_area_perimeter_and_mirror_moment():
    raw = study()
    raw.update(count=1, baseline=dict(section(95, 48, 4), corner_radius_mm=6))
    base = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["baseline"]
    assert base["floor_area_mm2"] == pytest.approx(70*48 - (4-math.pi)*36)
    assert base["wall_perimeter_mm"] == pytest.approx(2*(70+48) - (8-2*math.pi)*6)
    raw["options"] = [dict(section(95, w, 4), outer_width_mm=v, corner_radius_mm=6)
                      for w, v in [(40,48), (48,40)]]
    wide, narrow = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"]
    for k in ("floor_area_mm2", "wall_perimeter_mm", "removed_mm3"):
        assert wide[k] == pytest.approx(narrow[k])
    assert wide["removed_kg_m2"] > narrow["removed_kg_m2"]


def test_rounded_pockets_floor_area_and_trial_order():
    raw = study()
    for s in [raw["baseline"], *raw["options"]]:
        s["corner_radius_mm"] = 6
    raw["options"][2] = dict(section(88, 44, 4.5), corner_radius_mm=6)
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))
    assert r["trial"] == 2
    assert r["baseline"]["floor_area_mm2"] == pytest.approx(13932.540924061, abs=1e-7)
    a, b, c = r["options"][:3]
    assert a["floor_area_mm2"] == pytest.approx(14254.100998971, abs=1e-7)
    assert b["floor_area_mm2"] == pytest.approx(14198.280059180, abs=1e-7)
    assert a["extra_removed_kg_m2"] == pytest.approx(.0000520059071, abs=1e-12)
    assert b["extra_removed_kg_m2"] == pytest.approx(.0000788000688, abs=1e-12)
    assert 0 < c["web_plus_budget_mm"] < .01
    raw.update(web_plus_mm=.05, web_minus_mm=.05)
    varied = plan_radial_pockets(RadialPocketStudy.model_validate(raw))
    assert varied["trial"] == 1
    a, b, c = varied["options"][:3]
    assert a["reasons"] == c["reasons"] == ["removed_inertia"]
    assert b["radial_worst_ratio"] == pytest.approx(b["radial_ratio"]*(4.5/4.45)**3)
    raw.update(web_plus_mm=0, web_minus_mm=.2)
    assert "transverse_strip" in plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"][1]["reasons"]


@pytest.mark.parametrize("change", [dict(web_plus_mm=7.5), dict(web_minus_mm=4), dict(web_minus_mm=-.1),
                                    dict(baseline=dict(section(95, 4, 4), corner_radius_mm=6)),
                                    dict(baseline=dict(section(154, 48, 4), corner_radius_mm=6))])
def test_infeasible_round_or_depth(change):
    with pytest.raises(ValidationError):
        RadialPocketStudy.model_validate(dict(study(), **change))


def test_strip_ratios_and_volume_order():
    raw = study()
    raw["options"][0] = section(86, 43, 4.4)
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))
    assert r["trial"] == 1 and not r["production_release"]
    a, b, c, d = r["options"]
    assert a["radial_ratio"] == pytest.approx((79/95)**4*(4/4.4)**3)
    assert a["transverse_ratio"] == pytest.approx((4/4.4)**3)
    assert a["extra_removed_kg_m2"] == pytest.approx(0.000110008, abs=1e-9)
    assert b["removed_mm3"] < a["removed_mm3"]
    assert c["reasons"] == ["removed_inertia"]
    assert set(d["reasons"]) == {"radial_strip", "transverse_strip", "removed_inertia"}
    raw["max_radial_ratio"] = .1
    assert plan_radial_pockets(RadialPocketStudy.model_validate(raw))["trial"] is None


@pytest.mark.parametrize("change", [dict(count=0), dict(plate_mm=3.7), dict(density_kg_m3=-1),
                                    dict(options=[section(165, 26, 4)]), dict(max_radial_ratio=float("inf"))])
def test_invalid_inputs(change):
    with pytest.raises(ValidationError):
        RadialPocketStudy.model_validate(dict(study(), **change))


def test_mcp(svc):
    server = init(svc)

    async def check():
        r = await server.call_tool("cad_plan_radial_pockets", {"request": study()})
        assert r.structured_content["trial"] == 1
    anyio.run(check)


def paired():
    rect = dict(section(84, 28, 4.5), outer_mm=160, outer_width_mm=28, corner_radius_mm=6)
    env = dict(usable_radius_mm=172.5, first_angle_deg=0, min_wall_mm=7, wall_loss_mm=.8,
               openings=[dict(name="mount", center_mm=[0, 20], radius_mm=4)])
    return dict(study(), options=[rect, dict(rect, rib_mm=9)], envelope=env)


def test_paired_offset_and_web():
    raw = paired()
    a, b = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"]
    assert b["pocket_count"] == 8
    for key in ("removed_mm3", "wall_perimeter_mm", "floor_area_mm2"):
        assert b[key] == pytest.approx(2*a[key])
    assert b["removed_kg_m2"] == pytest.approx(
        2*a["removed_kg_m2"]+b["removed_mm3"]*2700*18.5**2*1e-15)
    c = b["clearances"]
    assert c["minimum_after_loss_mm"] == pytest.approx(8.2)
    # The group rotated 90 degrees is closer than the one on the X axis.
    assert c["nominal_mm"]["opening"] == pytest.approx(math.hypot(90-20, 18.5-8)-6-4)
    assert c["nominal_mm"]["rim"] == pytest.approx(172.5-math.hypot(154, 26.5)-6)
    assert c["nominal_mm"]["adjacent"] == pytest.approx(2*(63.5/math.sqrt(2)-6))
    raw["options"][1]["rib_mm"] = 7.5
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))
    assert "wall_clearance" in r["options"][1]["reasons"]


@pytest.mark.parametrize("point, gap", [([18.5,120], -18), ([36.5,120], 0), ([26.5,164], 0),
                                         ([32.5,160], math.hypot(6,6)-10)])
def test_rotated_circular_exclusion_and_corner(point, gap):
    raw = paired()
    raw["envelope"]["openings"][0]["center_mm"] = point
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"][1]
    assert r["clearances"]["nominal_mm"]["opening"] == pytest.approx(gap)
    assert r["clearances"]["nearest_opening"] == {"group_index": 1, "opening": "mount"}
    assert "wall_clearance" in r["reasons"]


def test_taper_and_adjacent_intersections():
    raw = paired()
    raw["options"] = [dict(section(85, 24, 4.5), outer_width_mm=40)]
    raw["envelope"]["openings"][0]["center_mm"] = [125, 23]
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"][0]
    assert r["clearances"]["nominal_mm"]["opening"] == pytest.approx(7/math.hypot(1,.1)-4)
    raw["envelope"]["openings"] = []
    raw["count"] = 32
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"][0]
    assert r["clearances"]["nominal_mm"]["adjacent"] < 0
    assert "wall_clearance" in r["reasons"]


def test_reject_tapered_pair_and_duplicate_hole_names():
    raw = paired()
    raw["options"][1]["outer_width_mm"] = 29
    with pytest.raises(ValidationError, match="constant"):
        RadialPocketStudy.model_validate(raw)
    raw = paired()
    raw["envelope"]["openings"] *= 2
    with pytest.raises(ValidationError, match="duplicate"):
        RadialPocketStudy.model_validate(raw)
