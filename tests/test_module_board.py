
import pytest

from cadmcp.changeset import _sha256


def _write(path, shape):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    previous = Interface_Static.IVal_s("write.surfacecurve.mode")
    try:
        assert Interface_Static.SetIVal_s("write.surfacecurve.mode", 0)
        assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
        assert writer.Write(str(path)) == IFSelect_RetDone
    finally:
        Interface_Static.SetIVal_s("write.surfacecurve.mode", previous)
    return dict(file=str(path), sha256=_sha256(path))


def _closure(axis="+Z"):
    return dict(basis="rigid trial", operation_anchor="1/9/1", separation_axis=axis, resolution_mm=.01)


def test_closure_first_obstacle_even_if_saved_pose_is_clear():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.product_closure import ClosureStudy, _approach

    moving = BRepPrimAPI_MakeBox(3, 4, 7).Solid()
    fixed = BRepPrimAPI_MakeBox(gp_Pnt(-9, 2, 0), 1, 1, 1).Solid()
    study = ClosureStudy(**_closure("-X"))
    trial = _approach(moving, fixed, study)
    lo, hi = trial["first_contact_offset_mm"]
    assert lo < 12 < hi and trial["inner_overlap_mm3"] == pytest.approx(12-lo)
    assert _approach(moving, fixed, study, budget=1)["reason"] == "distance_budget"
    assert _approach(moving, fixed, ClosureStudy(**_closure("+X")))["status"] == "clear_to_saved_pose"
