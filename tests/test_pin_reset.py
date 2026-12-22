import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.pin_reset import PinReset, plan_pin_reset


def request_data():
    stations = [dict(name=name, through_mm=[21.6, 22.1], gap_mm=[0, .2], blind_wall_min_mm=16.7,
                     rear_clearance_mm=.8, through_overlap_min_mm=18, blind_overlap_min_mm=13.8,
                     bottom_clearance_mm=.6) for name in ("left", "right")]
    return dict(
        assembly=dict(name="Old", title="Old trial", part_no="G1", components=[
            dict(id="S", source="part:Station"),
            dict(id="P", source="part:Pin", place=dict(offset=[0, 0, 3])),
            dict(id="Q", source="part:Pin", place=dict(offset=[5, 7, 0], rotate=[0, 90, 0]))]),
        study=dict(basis="trial", inset_mm=3, stop_error_mm=.15, stations=stations,
                   candidates=[dict(name="L35", length_mm=[34.8, 35.2])]),
        source="part:Pin", candidate="L35", increment_mm=.25, trial_name="New", trial_part_no="G2",
        trial_title="New trial", bindings=[
            dict(component="Q", station="right", rear_mm=[2, 7, 0], tail_mm=[5, 7, 0], tip_mm=[40, 7, 0]),
            dict(component="P", station="left", rear_mm=[0, 0, 0], tail_mm=[0, 0, 3], tip_mm=[0, 0, 38])])


def test_move_on_each_local_axis_and_recheck():
    req = PinReset.model_validate(request_data())
    before = req.model_dump()
    out = plan_pin_reset(req)
    assert before == req.model_dump()
    assert not out["production_release"] and out["assembly"]["title"] == "New trial"
    assert out["prior"]["status"] == "adjust_stop" and out["adjusted"]["status"] == "trial_only"
    assert out["adjusted"]["common_inset_mm"] == [1.45, 2.35]
    _, p, q = out["assembly"]["components"]
    assert p["place"]["offset"] == [0, 0, 2]
    assert q["place"]["offset"] == pytest.approx([4, 7, 0])
    assert out["moves"][0]["tip_mm"] == pytest.approx([39, 7, 0])


def test_reset_rejects_conflicting_study_resolution():
    data = request_data()
    data["study"]["increment_mm"] = .1
    with pytest.raises(ValueError, match="increment differs"):
        plan_pin_reset(PinReset.model_validate(data))


@pytest.mark.parametrize("pitch,expected", [(.2,2), (.45,1.8), (.7,2.1)])
def test_resolution(pitch, expected):
    req = PinReset.model_validate(dict(request_data(), increment_mm=pitch))
    assert plan_pin_reset(req)["inset_mm"] == expected


@pytest.mark.parametrize("fault", ["length", "axis", "rear", "dependent", "offset", "old", "incomplete",
                                   "repeat", "step", "impossible", "candidate", "expression", "source"])
def test_reject_unverified_edits(fault):
    data = request_data()
    components = data["assembly"]["components"]
    first = data["bindings"][0]
    if fault == "length":
        first["tip_mm"][0] += .3
    elif fault == "axis":
        first["tip_mm"][0] = -30
    elif fault == "rear":
        first["rear_mm"][1] += .2
    elif fault == "dependent":
        components[0]["place"] = dict(to="P.CS_Origin")
    elif fault == "offset":
        components[1]["place"]["offset"][2] += .5
    elif fault == "old":
        data["trial_name"] = "old"
    elif fault == "incomplete":
        data["bindings"].pop()
    elif fault == "repeat":
        first["station"] = "left"
    elif fault == "step":
        data["increment_mm"] = 1.2
    elif fault == "impossible":
        data["study"]["stations"][0]["rear_clearance_mm"] = 2.5
    elif fault == "candidate":
        data["candidate"] = "wrong"
    elif fault == "expression":
        components[1]["place"]["offset"][2] = "Length"
    else:
        data["source"] = "part:Different"
    with pytest.raises(ValueError):
        plan_pin_reset(PinReset.model_validate(data))


def test_mcp(svc):
    server = init(svc)

    async def check():
        result = await server.call_tool("cad_plan_pin_reset", {"request": request_data()})
        assert result.structured_content["inset_mm"] == 2
    anyio.run(check)
