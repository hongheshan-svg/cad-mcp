"""Concentric opening mass, STEP replay and independent source comparison."""
import base64
import hashlib
import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.recessed_plate import recessed_geometry
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.recessed_plate import export_recessed_plate

_POSE = [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, 20], [0, 0, 0, 1]]


def _plate(*, angle=0, clip=0, offset=0., head_x=0., pilot="M10"):
    if clip:
        a, b = 40-clip, 25-clip
        profile = dict(shape="polygon", points=[(-a, -25), (a, -25), (40, -b), (40, b),
                                               (a, 25), (-a, 25), (-40, b), (-40, -b)])
    else:
        profile = dict(shape="rect", width=80, height=50)
    sites = [(-20+offset, 0.), (20., 0.)]
    features = [dict(feature="hole", type="slot", size=10.5, slot_length=14, slot_angle=angle,
                     positions=sites, name="Clearance"),
                dict(feature="hole", name="Tap", type="tapped", size=pilot, positions=[(0, -15)]),
                dict(feature="hole", name="Center", type="simple", size=.1, positions=[(0, 0)])]
    for i, (x, y) in enumerate(reversed(sites)):
        features.append(dict(feature="pocket", depth=8, name=f"Head{i}",
                             profile=dict(shape="slot", angle=angle, width=16, length=30, center=(x+head_x, y))))
    return resolve_part(PartSpec(name="Plate", part_no="Trial", title="Test", material="Q235",
                                 base=dict(type="extrude", profile=profile, thickness=20), features=features))


def _geometry(p):
    return recessed_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)


@pytest.mark.parametrize("angle,clip,pilot,drill", [(0, 0, "M10", 8.5), (90, 3, "M14", 12)])
def test_shoulder_and_thread_pilot_volumes_are_counted_once(angle, clip, pilot, drill):
    p = _plate(angle=angle, clip=clip, pilot=pilot)
    stock = 80*50-2*clip**2
    narrow, wide = 14*10.5+math.pi*5.25**2, 14*16+math.pi*8**2
    expected = 20*(stock-math.pi*((drill/2)**2+.05**2))-2*(12*narrow+8*wide)
    assert p.volume_mm3 == pytest.approx(expected, abs=1e-8)
    assert _geometry(p)["volume"] == p.volume_mm3


@pytest.mark.parametrize("case", ["missing", "depth", "axis", "pitch", "outside", "overlap", "narrow", "finish"])
def test_unsupported_cut_arrangements_do_not_override_other_volume_models(case):
    p = _plate(offset=-6 if case == "outside" else 12 if case == "overlap" else 0)
    if case == "missing":
        p.pockets.pop()
    elif case == "depth":
        p.pockets[0]["depth"] = 7
    elif case == "axis":
        p.pockets[0]["profile"].data["angle"] = 90
    elif case == "pitch":
        p.pockets[0]["profile"].data["length"] = 29
    elif case == "narrow":
        p.pockets[0]["profile"].data.update(width=10, length=24)
    elif case == "finish":
        p.finishes.append({"type": "chamfer"})
    assert _geometry(p) is None


def test_no_recessed_stock_or_twice_traced_polygon_is_not_a_plate():
    p = _plate()
    assert recessed_geometry(None, None, p.pockets, p.holes, []) is None
    p.profile.shape = "polygon"
    p.profile.outline *= 2
    assert _geometry(p) is None


@pytest.fixture(scope="module")
def reference():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.channel_export import _solid

    # Bottom counter-slots cut with three separate tools per level, in source coordinates.
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-40, -25, 0), 80, 50, 20).Shape()

    def cut(tool):
        nonlocal shape
        shape = _solid(BRepAlgoAPI_Cut(shape, tool.Shape()).Shape())

    def cylinder(x, y, r, h):
        cut(BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1)), r, h))

    cylinder(0, 15, 4.25, 22)
    cylinder(0, 0, .05, 22)
    for x in (-20, 20):
        for r, h in [(8, 9), (5.25, 22)]:
            cylinder(x-7, 0, r, h)
            cylinder(x+7, 0, r, h)
            cut(BRepPrimAPI_MakeBox(gp_Pnt(x-7, -r, -1), 14, 2*r, h))
    return _roundtrip({"Plate": shape})[1]


def test_reopen_and_register_opposite_face(reference):
    result = export_recessed_plate(_plate(), reference, source_to_part=_POSE)
    assert result["passed"] and result["difference"]["same_solid"] and result["source_checked"]
    assert not result["thread_verified"] and not result["native_verified"] and not result["production_release"]
    assert hashlib.sha256(reference).hexdigest() == result["source_sha256"]
    assert hashlib.sha256(base64.b64decode(result["step_base64"])).hexdigest() == result["sha256"]
    assert [row["diameter_mm"] for row in result["holes"]] == [8.5, .1]
    for row in result["slots"]:
        assert row["head_z_mm"] == [12, 20] and row["slot_z_mm"] == [0, 12]
    assert len(result["slots"]) == 2


def test_equal_mass_wrong_recess_location_is_not_accepted(reference):
    result = export_recessed_plate(_plate(offset=.3), reference, source_to_part=_POSE)
    delta = result["difference"]
    assert not result["passed"] and not delta["same_solid"]
    assert delta["volume_delta_mm3"] == pytest.approx(0., abs=1e-6)
    assert delta["added"]["volume_mm3"] == pytest.approx(2*0.3*(8*8+5.25*12))
    assert delta["removed"]["volume_mm3"] == pytest.approx(delta["added"]["volume_mm3"])


def test_shifted_shoulder_and_improper_registration_are_rejected(reference):
    with pytest.raises(ValueError, match="unsupported"):
        export_recessed_plate(_plate(head_x=.25), reference, source_to_part=_POSE)
    with pytest.raises(ValueError, match="rigid"):
        export_recessed_plate(_plate(), reference, source_to_part=[[-1, 0, 0, 0], *_POSE[1:]])


def test_nominal_export_alone_does_not_verify_source():
    pytest.importorskip("OCP")
    p = _plate(angle=90, clip=3, pilot="M14")
    nominal = export_recessed_plate(p)
    assert nominal["passed"] and not nominal["source_checked"]
    assert nominal["source_sha256"] is None and nominal["difference"] is None
    assert len(nominal["slots"]) == 2 and all(row["angle_deg"] == 90 for row in nominal["slots"])
    with pytest.raises(ValueError, match="requires STEP"):
        export_recessed_plate(p, source_to_part=_POSE)
