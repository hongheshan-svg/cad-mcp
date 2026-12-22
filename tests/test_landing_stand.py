import asyncio

import pytest

from cadmcp.design_workflow import plan_workflow
from cadmcp.gateway import server
from cadmcp.gateway.checked_build import CheckedBuild
from cadmcp.ir.assembly_resolve import SourceInfo, resolve_assembly
from cadmcp.ir.resolve import resolve_part
from cadmcp.landing_stand import LandingStand, plan_landing_stand
from cadmcp.library import Library


def example():
    feet = dict(pad=dict(low_mm=[-50, -30], high_mm=[50, 30]))
    seats = dict(start=dict(low_mm=[-50, -100], high_mm=[100, 100]),
                 end=dict(low_mm=[106, -100], high_mm=[406, 100]))
    load = dict(center_mm=[0, 0], margin_mm=5, uncertainty_mm=[10, 10])
    slide = dict(basis="rectangles", direction="+X", stroke_mm=300, feet=feet, seats=seats, loads=dict(case=load))
    duty = dict(basis="trial", gross_kg=10, vertical_factor=1.5, horizontal_N=10, force_height_mm=200,
                friction_min=.3, strip_mm=40, deflection_limit_mm=.3, level_error_mm=.1,
                step_limit_mm=.5, overhead_gap_mm=1, overhead_reserve_mm=.3)
    return dict(name="Stand", slide=slide, seat="end", height_mm=160, base_mm=6, web_mm=6, decks_mm=[6, 10],
                material="Q235", density_kg_m3=7850, modulus_MPa=200000, allowable_MPa=80, duties=dict(case=duty))


def trial(req):
    return plan_landing_stand(LandingStand.model_validate(req))["trials"][-1]


def test_route_and_tool():
    plan = plan_workflow([], Library.default(), activities=["landing-stand"])
    assert "motion#落地承接架试算" in plan["topics"]
    assert "cad_plan_landing_stand" in plan["activities"]["suggested_tools"]
    r = asyncio.run(server.mcp.call_tool("cad_plan_landing_stand", dict(request=example()))).structured_content
    assert r["ok"] and r["selection_review"]["preferred"] == []
    assert not (r["motion_authorized"] or r["purchase_authorized"] or r["production_release"])
    assert r["deck_center_mm"] == [256, 0]
    common, unique = r["trials"]
    assert [i["quantity"] for i in common["bom"]] == [2, 2]
    assert [i["quantity"] for i in unique["bom"]] == [1, 1, 2]
    assert len(common["trial_steps"]) == 6 and len(unique["trial_steps"]) == 8


def test_resolved_placement_and_bom():
    r = trial(example())
    plan = CheckedBuild(change_id="test", steps=r["trial_steps"], dry_run=True)
    sources = {}
    for step in plan.steps:
        if step.spec.kind == "part":
            p = resolve_part(step.spec)
            key = "part:"+p.name
            sources[key] = SourceInfo(key, "part", p.part_no, p.title, p.material, 0, p.bbox, p.references)
        if step.spec.kind == "drawing":
            assert step.spec.title_block["designer"] == "AI"
    asm = resolve_assembly(plan.steps[3].spec, sources.__getitem__)
    assert len(asm.instances) == 4 and len(asm.bom()) == 3
    assert r["nominal_mass_kg"] == pytest.approx((300*200*16+2*300*144*6)*7850/1e9)
    assert r["status"] == "screened"


def test_strip_and_stability():
    req = example()
    req["duties"]["case"].update(horizontal_N=200, level_error_mm=.7)
    r = trial(req)
    case = r["duties"]["case"]
    force = 10*1.5*9.80665
    q = 40*10*7850*9.80665/1e9
    inertia = 40*10**3/12
    assert case["sag_mm"] == pytest.approx((force*200**3/48+5*q*200**4/384)/(200000*inertia))
    assert case["stress_MPa"] == pytest.approx((force*200/4+q*200**2/8)*5/inertia)
    assert {"sliding", "overturning", "level", "overhead"} <= set(case["holds"])
    assert case["floor_shear_shortfall_N"] == pytest.approx(200-r["nominal_mass_kg"]*9.80665*.3)
    assert case["floor_moment_shortfall_Nmm"] == pytest.approx(40000-r["nominal_mass_kg"]*9.80665*100)


def test_extra_table_cannot_hide_short_receiver():
    req = example()
    seats = req["slide"]["seats"]
    seats["end"]["high_mm"][0] = 290
    seats["extra"] = dict(low_mm=[290, -100], high_mm=[400, 100])
    c = trial(req)["duties"]["case"]
    assert c["checks"]["projection"] and c["holds"] == ["receiver_at_exit"]


@pytest.mark.parametrize("direction", ["-X", "+Y", "-Y"])
def test_other_axes(direction):
    req = example()
    req["slide"]["direction"] = direction
    for name in ("seats", "feet"):
        for rect in req["slide"][name].values():
            lo, hi = rect.values()
            if direction.startswith("-"):
                lo[0], hi[0] = -hi[0], -lo[0]
            if direction.endswith("Y"):
                lo.reverse()
                hi.reverse()
    assert trial(req)["status"] == "screened"
    assert trial(req)["bom"][0]["size_mm"] == [300, 200, 10]


@pytest.mark.parametrize("patch", [dict(decks_mm=[1, 1]), dict(web_mm=100), dict(height_mm=10),
                                    dict(seat="missing"), dict(duties={}), dict(name="../outside")])
def test_invalid(patch):
    with pytest.raises(ValueError):
        trial({**example(), **patch})
