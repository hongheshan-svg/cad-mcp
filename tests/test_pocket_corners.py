"""Inspect the cut feature itself, not a sketch command's success flag."""
from copy import deepcopy
from types import SimpleNamespace
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import NON_CRITICAL, OpFailed, SwExecutor
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.pocket_corners import check_corners, compare_corner_rims


def operations(face="bottom", radius=3, center=(0, 0)):
    spec = PartSpec(name="Blank", part_no="TEST", material="AL6061", title="Plate",
                    base=dict(type="extrude", thickness=12, profile=dict(shape="rect", width=80, height=50)),
                    features=[dict(feature="pocket", name="Bay", face=face, depth=7,
                                   profile=dict(shape="rect", center=center, width=30, height=20, corner_radius=radius))])
    return compile_part(spec, resolve_part(spec))


def plan():
    return next(o.args["plan"] for o in operations() if o.op == "verify_pocket_corners")


def walls():
    items = []
    for x in (-12, 12):
        for y in (-7, 7):
            items.append(dict(kind="cylinder", reversed=True, diameter_mm=6., area_mm2=math.pi*3*7/2,
                              arcs=[dict(diameter_mm=6., center_mm=[x, y, z]) for z in (7, 0)],
                              lines=[[[a, b, z] for z in (0, 7)] for a, b in
                                     [(x, math.copysign(10, y)), (math.copysign(15, x), y)]]))
    return items


def test_both_plate_sides_and_critical_order():
    for face, z in (("bottom", [0, 7]), ("top", [5, 12])):
        ops = operations(face)
        cuts = [i for i, o in enumerate(ops) if o.op == "extrude_cut"]
        op = ops[cuts[0]+1]
        assert op.op == "verify_pocket_corners" and op.op not in NON_CRITICAL
        assert op.args["feature"] == "Bay" and op.args["plan"]["z_mm"] == z
    for ops in [operations(radius=0), operations(radius=10), operations(center=(25, 0))]:
        assert not any(o.op == "verify_pocket_corners" for o in ops)
    assert check_corners(plan(), walls()[::-1])["tangent_edges"] == 8


@pytest.mark.parametrize("problem", ["missing", "duplicate", "depth", "radius", "outside", "tangent", "area", "nan"])
def test_corner_corruption_stops_before_drawing(problem):
    fs = walls()
    if problem == "missing":
        fs.pop()
    elif problem == "duplicate":
        fs[0] = deepcopy(fs[1])
    elif problem == "depth":
        fs[0]["arcs"][0]["center_mm"][2] -= .1
    elif problem == "radius":
        fs[0]["arcs"][1]["diameter_mm"] += .02
    elif problem == "outside":
        fs[0]["reversed"] = False
    elif problem == "tangent":
        fs[0]["lines"][1][0][0] += 6
    elif problem == "area":
        fs[0]["area_mm2"] *= 3
    else:
        fs[0]["lines"][0][0][2] = float("nan")
    with pytest.raises(ValueError):
        check_corners(plan(), fs)


def test_sw_missing_feature_walls_fail_closed():
    ex = SimpleNamespace(features={"Bay": SimpleNamespace(GetFaces=lambda: ())})
    with pytest.raises(OpFailed, match="Bay: invalid pocket corners"):
        SwExecutor.op_verify_pocket_corners(ex, "Bay", plan())


def test_sparse_archive_does_not_prove_trim():
    faces = [dict(radius_mm=3., circular_rims=[dict(radius_mm=3., center_mm=r["center_mm"])
                                                for r in f["arcs"]]) for f in walls()]
    report = compare_corner_rims({"Bay": plan()}, faces[:1] + faces[:3])
    assert len(report["ambiguous"]) == len(report["missing"]) == 1
    assert report["loss_if_square_mm3"] == pytest.approx((1-math.pi/4)*9*7)
    assert not report["trim_verified"] and not report["production_release"]
