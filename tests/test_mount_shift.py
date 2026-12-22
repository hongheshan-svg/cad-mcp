import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.mount_shift import MountShift, plan_mount_shift


def data():
    components = [dict(id=n, source="part:"+n, place=dict(offset=[x, 0, 0], mode="offset_csys"))
                  for n, x in [("Base", 30), ("Front", 28), ("Back", 58)]]
    sites = [dict(tap="Base", plate=side, entry_mm=[x,y,0], inward=[normal,0,0],
                  drill_diameter_mm=4.2, drill_depth_mm=depth,
                  clearance_diameter_mm=5.5, web_mm=4, hole_type="plain")
             for side, x, normal, depth in [("Front",30,1,23), ("Back",53,-1,12)] for y in [-7,7]]
    return dict(assembly=dict(name="Old", part_no="A", title="Test", components=components, mounting_sites=sites),
                tap="Base", replacement="part:Thicker", trial_name="New", trial_part_no="B", basis="trial",
                fixed_point_mm=[30,1,0], inward=[1,0,0], old_mm=23, new_mm=23.4,
                followers=["Back"], through_indices=[0,1])


@pytest.mark.parametrize("thickness", [23.4, 22.6])
def test_followers_move_once_while_front_stays(thickness):
    req = MountShift.model_validate(dict(data(), new_mm=thickness))
    before = req.model_dump()
    out = plan_mount_shift(req)
    assert req.model_dump() == before and not out["production_release"]
    assert out["moved_site_indices"] == [2,3]
    assert len(out["shifts"]) == 1
    base, front, back = out["assembly"]["components"]
    assert base["source"] == "part:Thicker"
    assert front["place"]["offset"] == [28,0,0]
    assert back["place"]["offset"] == pytest.approx([35+thickness,0,0])
    sites = out["assembly"]["mounting_sites"]
    assert [s["drill_depth_mm"] for s in sites] == [thickness,thickness,12,12]
    assert [s["entry_mm"][0] for s in sites] == pytest.approx([30,30,30+thickness,30+thickness])


@pytest.mark.parametrize("fault", ["follower","wrong_plane","through","blind","index","expression",
                                   "dependent","direction","same","unit","repeat","false_index"])
def test_ambiguous_changes_rejected(fault):
    raw = data()
    sites = raw["assembly"]["mounting_sites"]
    parts = raw["assembly"]["components"]
    if fault == "follower":
        raw["followers"] = ["Front"]
    elif fault == "wrong_plane":
        sites[2]["entry_mm"][0] += .2
    elif fault == "through":
        raw["through_indices"] = [0]
    elif fault == "blind":
        raw["new_mm"] = 11
    elif fault == "index":
        raw["through_indices"].append(2)
    elif fault == "expression":
        parts[2]["place"]["offset"][0] = "X"
    elif fault == "dependent":
        parts[1]["place"]["to"] = "Back.CS_Origin"
    elif fault == "direction":
        sites[3]["inward"] = [0,1,0]
    elif fault == "same":
        raw["replacement"] = "part:Base"
    elif fault == "unit":
        raw["inward"] = [2,0,0]
    elif fault == "repeat":
        raw["followers"] *= 2
    else:
        raw["through_indices"] = [False, True]
    with pytest.raises((ValueError, ValidationError)):
        plan_mount_shift(MountShift.model_validate(raw))


def test_unknown_unrelated_site_is_not_carried_into_new_assembly():
    raw = data()
    sites = raw["assembly"]["mounting_sites"]
    sites.append(dict(sites[0], tap="Missing"))
    with pytest.raises(ValueError, match="unknown mounting instance"):
        plan_mount_shift(MountShift.model_validate(raw))


def test_mcp(svc):
    server = init(svc)

    async def check():
        result = await server.call_tool("cad_plan_mount_shift", {"request": data()})
        assert result.structured_content["through_indices"] == [0,1]
    anyio.run(check)
