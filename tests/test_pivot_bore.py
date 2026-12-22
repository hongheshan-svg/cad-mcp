"""Real OCCT geometry only, including reversed cone and cylinder directions."""
import json

import pytest

from cadmcp.learn.channel_export import _solid
from cadmcp.learn.pivot_bore import inspect_pivot_bore
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape
from cadmcp.learn.step_pair import _read, _write_step

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def axis(z, sign=1):
    return gp_Ax2(gp_Pnt(3., -5., z), gp_Dir(0, 0, sign))


def cut(part, tool):
    return _solid(_cut_shape(part, tool.Shape()))


def blank(depth=20):
    box = _box(-30, 50, -40, 30, -9, 9)
    return cut(box, BRepPrimAPI_MakeCylinder(axis(10, -1), 20., depth))


def test_plain_bore_translation_and_round_trip():
    part = _read(_write_step(blank()))
    result = inspect_pivot_bore(part, (3, -5), [-9, 9])
    assert result["passed"] and result["through"] and result["center_mm"] == [3., -5.]
    assert result["diameter_mm"] == 40. and result["cylinder_span_mm"] == [-9., 9.]
    assert result["usable_length_mm"] == 18.
    assert result["top_chamfer_mm"] == result["bottom_chamfer_mm"] == 0. and not result["chamfers"]
    json.dumps(result, allow_nan=False)


def test_top_chamfer_and_unrelated_bore():
    plate = cut(blank(), BRepPrimAPI_MakeCone(axis(8), 20., 22., 2.))
    plate = cut(plate, BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(39, -5, -10), gp_Dir(0, 0, 1)), 3., 20.))
    result = inspect_pivot_bore(_read(_write_step(plate)), [3, -5], (-9., 9.))
    assert result["usable_length_mm"] == 17. and result["cylinder_span_mm"] == [-9., 8.]
    assert result["top_diameter_mm"] == pytest.approx(42.) and result["bottom_diameter_mm"] == 40.
    top, = result["chamfers"]
    assert top["side"] == "top" and top["span_mm"] == pytest.approx([8., 9.])
    assert top["axial_mm"] == pytest.approx(1.) and top["radial_mm"] == pytest.approx(1.)
    assert top["angle_deg"] == pytest.approx(45.)


def test_each_end_measured_independently_without_assuming_45_degrees():
    plate = cut(blank(), BRepPrimAPI_MakeCone(axis(8), 20., 22., 2.))
    plate = cut(plate, BRepPrimAPI_MakeCone(axis(-7, -1), 20., 22., 4.))
    result = inspect_pivot_bore(plate, (3, -5), [-9, 9])
    assert result["usable_length_mm"] == 15. and result["bottom_chamfer_mm"] == pytest.approx(2.)
    bottom, top = result["chamfers"]
    assert bottom["side"] == "bottom" and top["side"] == "top"
    assert bottom["radial_mm"] == pytest.approx(1.) and bottom["angle_deg"] == pytest.approx(26.565051)


@pytest.mark.parametrize("defect", ["blind", "counterbore", "lateral", "interrupted_bevel", "boss"])
def test_no_credit_for_incomplete_walls_or_nonconical_ends(defect):
    plate = blank()
    if defect == "blind":
        plate = blank(19-.1)
    elif defect == "counterbore":
        plate = cut(plate, BRepPrimAPI_MakeCylinder(axis(8), 21., 2.))
    elif defect == "lateral":
        transverse = gp_Ax2(gp_Pnt(3, -5, 0), gp_Dir(1, 0, 0))
        # A very small side hole can escape a relative wall-area check.
        plate = cut(plate, BRepPrimAPI_MakeCylinder(transverse, .015, 50.))
    elif defect == "interrupted_bevel":
        plate = cut(plate, BRepPrimAPI_MakeCone(axis(8), 20., 22., 2.))
        transverse = gp_Ax2(gp_Pnt(3, -5, 8.5), gp_Dir(1, 0, 0))
        plate = cut(plate, BRepPrimAPI_MakeCylinder(transverse, .1, 50.))
    elif defect == "boss":
        plate = BRepPrimAPI_MakeCylinder(axis(-9), 20., 18.).Solid()
    with pytest.raises(ValueError):
        inspect_pivot_bore(plate, (3, -5), [-9, 9])


@pytest.mark.parametrize("pivot,span", [
    ((3.01, -5.), (-9., 9.)), ((3., -5.), (-9., 8.)), ((3., -5.), (-10., 9.)),
    ((3., -5.), (9., -9.)), ((float("nan"), -5.), (-9., 9.)),
])
def test_wrong_pivot_or_span(pivot, span):
    with pytest.raises(ValueError):
        inspect_pivot_bore(blank(), pivot, span)
