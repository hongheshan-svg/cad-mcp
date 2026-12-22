from hashlib import sha256

import pytest

from cadmcp.stepped_flange import CaptiveJoint
from test_stepped_flange import part


@pytest.fixture(scope="module")
def bodies():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.locator_walls import _items
    from cadmcp.learn.stepped_flange import replay
    from cadmcp.ir.resolve import resolve_part

    def axis(x, y, z):
        return gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1))

    def dump(body):
        single, = _items(body, TopAbs_SOLID, "Solid")
        return _roundtrip({"P": single})[1]

    plate = BRepPrimAPI_MakeBox(gp_Pnt(-70, -70, 0), 140, 140, 15).Shape()
    for x in (-30, 30):
        for y in (-25, 25):
            bit = BRepPrimAPI_MakeCylinder(axis(x, y, -1), 4.25, 17).Shape()
            plate = BRepAlgoAPI_Cut(plate, bit).Shape()
    pin = BRepPrimAPI_MakeCylinder(22.5, 8.5).Shape()
    for extra in (BRepPrimAPI_MakeCone(axis(0, 0, 8.5), 22.5, 21.5, 1),
                  BRepPrimAPI_MakeCylinder(axis(0, 0, 9.5), 14, 34)):
        pin = BRepAlgoAPI_Fuse(pin, extra.Shape()).Shape()
    return dump(plate), dump(pin), replay(resolve_part(part())), part().parameters


def check(bodies, export=False, **changes):
    from cadmcp.learn.captive_joint import check_joint
    data = dict(plate_inward="+Z", head_to_stem="+Z", axial_demand_mm=.5, radial_demand_mm=.5)
    for k, raw in zip(("plate", "insert"), bodies[:2]):
        data[k] = dict(file=k+".step", sha256=sha256(raw).hexdigest())
    return check_joint(CaptiveJoint(**dict(data, **changes)), *bodies, export_step=export)


def test_contact_planes_and_overtravel(bodies):
    r = check(bodies, export=True)
    assert r["insert"]["head_thickness_mm"] == pytest.approx(9.5)
    assert r["axial_play_mm"] == pytest.approx(.5)
    assert r["head_radial_gap_mm"] == pytest.approx(.5)
    assert min(r["contact_mm2"].values()) > 0
    assert len(r["poses"]) == 15 and not r["issues"]
    assert r["beyond_limit"]["shoulder_overlap_mm3"] > 0
    assert r["beyond_limit"]["radial_overlap_mm3"] > 0
    assert r["diagnostic"]["solids"] == 3
    assert not r["thread_confirmed"] and not r["motion_authorized"] and not r["production_release"]


def test_demand_exceeds_end_faces(bodies):
    r = check(bodies, export=True, axial_demand_mm=.6, radial_demand_mm=.51)
    assert set(r["issues"]) == {"insufficient_axial_play", "insufficient_head_clearance", "sampled_interference"}
    assert "diagnostic" not in r


def test_wrong_mounting_orientation(bodies):
    with pytest.raises(ValueError, match="pattern"):
        check(bodies, plate_inward="-X")
    with pytest.raises(ValueError, match="retaining face"):
        check(bodies, head_to_stem="-Z")


def fit(**changes):
    from cadmcp.captive_fit import FitBudget
    values = dict(basis="synthetic limits", opening_diameter_pm_mm=.05, insert_diameter_pm_mm=.05,
                  seat_depth_pm_mm=.05, head_thickness_pm_mm=.05, closure_pm_mm=.03,
                  plate_thickness_pm_mm=.05, chamfer_pm_mm=.05, eccentricity_mm=.04,
                  axial_reserve_mm=.05, radial_reserve_mm=.05, max_axial_play_mm=.9,
                  max_radial_play_mm=.85, minimum_stop_land_mm=2, minimum_bore_length_mm=8,
                  diameter_step_mm=.1, depth_step_mm=.1)
    return FitBudget(**dict(values, **changes))


def fit_request(plate=b"", pin=b"", **changes):
    from test_stepped_flange import request_for
    return request_for(joint=dict(plate=dict(file="base.step", sha256=sha256(plate).hexdigest()),
                                  insert=dict(file="pin.step", sha256=sha256(pin).hexdigest()),
                                  plate_inward="+Z", head_to_stem="+Z",
                                  axial_demand_mm=.5, radial_demand_mm=.5, fit=fit(**changes)))


def test_fit_revision_and_both_gauges(bodies):
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.stepped_flange import plan_flange
    plate, pin, flange, _ = bodies
    source = _roundtrip({"Flange": flange})[1]
    result = plan_flange(fit_request(plate, pin), source, plate=plate, insert=pin)
    assert not result["issues"]
    f = result["fit"]
    assert f["insert"]["stop_diameter_mm"] == 43
    assert f["insert"]["stem_diameter_mm"] == 28
    assert f["before"]["issues"] == ["short_axial_travel", "head_clearance"]
    assert not f["before"]["sweep"]["clear"] and f["after"]["sweep"]["clear"]
    assert f["after"]["dimensions_mm"] == dict(Bore=30, Socket=46.3, SocketDepth=10.2)
    assert f["after"]["head_radial_range_mm"] == [.56, .74]
    assert f["after"]["axial_range_mm"] == [.57, .83]
    assert result["trial"]["part"]["part_no"].endswith("-T2")
    assert result["trial"]["drawing"]["title_block"]["revision"] == "T2"
    assert not result["production_release"]
    blocked = plan_flange(fit_request(plate, pin, max_axial_play_mm=.8), source, plate=plate, insert=pin)
    assert blocked["issues"] == ["excess_axial_play"] and blocked["trial"] is None


@pytest.mark.parametrize(("changes", "issue"), [
    (dict(minimum_bore_length_mm=13), "bore_length"),
    (dict(minimum_stop_land_mm=7), "retaining_land"),
    (dict(diameter_step_mm=1), "excess_head_play"),
    (dict(chamfer_pm_mm=.2), "rim_budget"),
])
def test_reject_bad_fit_limit(changes, issue):
    from cadmcp.captive_fit import size_openings
    joint = fit_request(**changes).joint
    pin = dict(head_diameter_mm=45, head_thickness_mm=9.5, stop_diameter_mm=43, stem_diameter_mm=29)
    result = size_openings(joint, part().parameters, pin, .2)
    assert issue in result["after"]["issues"]
    assert result["after"]["dimensions_mm"]["Bore"] == (31 if changes.get("diameter_step_mm") else 30.3)


def test_non_cylindrical_projection_rejected(bodies):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.captive_joint import insert_envelope
    from cadmcp.learn.locator_walls import _items
    from cadmcp.learn.step_pair import _read
    _, raw, _, params = bodies
    lobe = BRepPrimAPI_MakeBox(gp_Pnt(13, -2, 12), 2, 4, 5).Shape()
    body, = _items(BRepAlgoAPI_Fuse(_read(raw), lobe).Shape(), TopAbs_SOLID, "Solid")
    with pytest.raises(ValueError, match="outside assumed"):
        insert_envelope(_roundtrip({"Pin": body})[1], "+Z", params)
