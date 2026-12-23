import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.linear_chain import LinearChain, plan_linear_chain
from cadmcp.radial_pockets import RadialPocketStudy, plan_radial_pockets
import retired_entries as retired


def dim(name, size, mode="general", deviations=None):
    return dict(name=name, nominal_mm=size, mode=mode, deviations_mm=deviations)


def chain():
    return dict(basis="drawing", grade_1804_2000="m", total=dim("plate", 22),
                segments=[dim("depth", 15.5), dim("web", 6.5)])


def solve(raw):
    return plan_linear_chain(LinearChain.model_validate(raw))


def test_closed_projection_and_reference():
    raw = chain()
    r = solve(raw)
    assert r["all_dimensions_controlled"] and r["status"] == "review_required"
    web = r["dimensions"]["web"]
    assert web["feasible_mm"] == [6.3, 6.7] and web["implied_mm"] == [6.1, 6.9]
    raw["segments"][1]["mode"] = "reference"
    r = solve(raw)
    assert r["dimensions"]["web"]["feasible_mm"] == [6.1, 6.9]
    assert r["dimensions"]["web"]["specified_mm"] is None
    assert not r["all_dimensions_controlled"] and not r["production_release"]


def test_asymmetric_stack_and_infeasible():
    raw = chain()
    raw["segments"] = [dim("a", 8, "explicit", [.1,.2]), dim("b", 6, "explicit", [0,0]),
                       dim("c", 8, "explicit", [-.2,.3])]
    raw["total"]["mode"] = "reference"
    assert solve(raw)["dimensions"]["plate"]["feasible_mm"] == [21.9,22.5]
    raw["total"] = dim("plate", 22, "explicit", [-.4,-.2])
    r = solve(raw)
    assert r["reasons"] == ["incompatible_limits"]
    assert all(q["feasible_mm"] is None for q in r["dimensions"].values())
    raw["total"] = dim("plate", 22, "explicit", [-.1,-.1])
    assert solve(raw)["dimensions"]["c"]["feasible_mm"] == [7.8,7.8]


@pytest.mark.parametrize("size,dev", [(.5,.1), (3,.1), (6,.1), (6.00001,.2), (30,.2), (120,.3),
                                       (400,.5), (1000,.8), (2000,1.2), (4000,2)])
def test_bands(size, dev):
    raw = chain()
    raw["total"] = dim("plate", size+1, "reference")
    raw["segments"] = [dim("a", size), dim("b", 1)]
    assert solve(raw)["dimensions"]["a"]["specified_mm"] == pytest.approx([size-dev, size+dev])


@pytest.mark.parametrize("grade,size", [("f",2001), ("m",4001), ("v",3), ("c",.3)])
def test_no_extrapolation(grade,size):
    raw = chain()
    raw.update(grade_1804_2000=grade, total=dim("plate",size+1,"reference"),
               segments=[dim("a",size),dim("b",1,"explicit",[0,0])])
    with pytest.raises(ValueError, match="no GB/T"):
        solve(raw)


@pytest.mark.parametrize("fault", ["grade","explicit","duplicate","multiple","closure","order"])
def test_invalid(fault):
    raw = chain()
    a,b = raw["segments"]
    if fault == "grade":
        raw.pop("grade_1804_2000")
    elif fault == "explicit":
        a["mode"] = "explicit"
    elif fault == "duplicate":
        a["name"] = " WEB "
    elif fault == "multiple":
        a["mode"] = b["mode"] = "reference"
    elif fault == "order":
        a.update(mode="explicit", deviations_mm=[.2,-.2])
    else:
        b["nominal_mm"] = 6
    with pytest.raises(ValidationError):
        solve(raw)


def test_chain_mcp(svc):
    server = retired.init(svc)

    async def check():
        r = await server.call_tool("cad_plan_linear_chain", {"request":chain()})
        assert r.structured_content == solve(chain())
    anyio.run(check)


def test_limits_screen_shallow_and_thin_independently():
    section = dict(inner_mm=92, outer_mm=150, inner_width_mm=44, outer_width_mm=46, corner_radius_mm=6, web_mm=7)
    raw = dict(basis="nominal baseline", plate_mm=22, count=6, density_kg_m3=7850,
               min_extra_removed_kg_m2=.00265, max_radial_ratio=.4, max_transverse_ratio=.72,
               baseline=dict(section, inner_mm=80, inner_width_mm=18, web_mm=6), options=[section])
    assert plan_radial_pockets(RadialPocketStudy.model_validate(raw))["trial"] == 0
    raw["limits"] = dict(grade_1804_2000="m", plate=dict(mode="general"),
                         depth=dict(mode="general"), web=dict(mode="general"))
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))
    assert r["trial"] is None and r["options"][0]["reasons"] == ["removed_inertia"]
    assert "confirm_closed_chain_controls" in r["pending"]
    raw["limits"]["gross_slope_kg_m2_per_mm"] = .0103
    net = plan_radial_pockets(RadialPocketStudy.model_validate(raw))["options"][0]
    assert net["reasons"] == ["net_inertia"]
    worst = net["worst_net_case"]
    assert worst["net_reduction_kg_m2"] == pytest.approx(.000799015736830, abs=1e-12)
    assert worst["plate_mm"] == 22.2 and worst["web_mm"] == pytest.approx(7.2)
    raw["limits"].pop("gross_slope_kg_m2_per_mm")
    raw["limits"]["web"]["mode"] = "reference"
    r = plan_radial_pockets(RadialPocketStudy.model_validate(raw))
    assert r["options"][0]["reasons"] == ["transverse_strip", "removed_inertia"]
    with pytest.raises(ValidationError):
        RadialPocketStudy.model_validate(dict(raw,web_plus_mm=.1))


def test_inertia_extreme_uses_one_feasible_set_of_dimensions():
    from cadmcp.radial_pockets import _worst_net

    dims = solve(chain())["dimensions"]
    # The shallowest depth and the thickest plate cannot coexist with this web.
    high = _worst_net(dims, 22, 15.5, 0, 1, 2)
    assert high["plate_mm"] == 22.2
    assert high["depth_mm"] == pytest.approx(15.5)
    assert high["web_mm"] == pytest.approx(6.7)
    assert high["net_reduction_kg_m2"] == pytest.approx(-.4)
    middle = _worst_net(dims, 22, 15.5, 0, 1, .5)
    assert middle["plate_mm"] == pytest.approx(22.0)
    assert middle["depth_mm"] == pytest.approx(15.3)
    assert middle["net_reduction_kg_m2"] == pytest.approx(-.2)
