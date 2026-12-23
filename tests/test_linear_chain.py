import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.linear_chain import LinearChain, plan_linear_chain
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
