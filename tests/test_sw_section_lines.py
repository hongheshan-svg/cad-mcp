"""A correct section name and base view alone cannot locate an offset rail cut."""
from types import SimpleNamespace as NS

import pytest
from test_sw_rail_sections import compile_rail

from cadmcp.adapters.solidworks import plate_identity
from cadmcp.adapters.solidworks.executor import OpFailed


@pytest.fixture(scope="module")
def plan():
    ops = compile_rail(236, 12.3, -68.5, -68.5, .8)
    return ops[-1].args["expected_hole_dimensions"]["identity"]


def drawing(tmp_path):
    path = tmp_path / "Rail.SLDDRW"
    source = NS(GetPathName=lambda: "Rail.SLDPRT", GetCustomInfoValue=lambda *_: "RAIL-01")
    doc = NS(GetPathName=lambda: str(path), GetCustomInfoValue=source.GetCustomInfoValue)
    top = NS(Name="V1", Angle=0., ReferencedDocument=source, ReferencedConfiguration="A",
             GetOrientationName=lambda: "*Front", ModelToViewTransform=(.1645, .1866, .8))
    iso = NS(Name="V2", ReferencedDocument=source, ReferencedConfiguration="A")

    def child(name, label, raw):
        view = NS(Name=name, Type=2, ReferencedDocument=None, ReferencedConfiguration="", GetBaseView=lambda: top)
        section = NS(GetView=lambda: top, GetSectionView=lambda: view, GetLabel=lambda: label,
                     GetPartialSection=lambda: False, GetDisplayOnlySurfaceCut=lambda: False,
                     GetLineInfo=lambda: raw, GetReversedCutDirection=lambda: label == "A")
        view.GetSection = lambda: section
        return view

    def point(p):
        return NS(MultiplyTransform=lambda t: NS(ArrayData=[t[0]+p[0]*t[2], t[1]+p[1]*t[2], 0]))

    views = dict(top=top, iso=iso, front=child("V3", "A", (.0641, .1866, 0, .2649, .1866, 0)),
                 left=child("V4", "B", (.1097, .159, 0, .1097, .2142, 0)))
    return NS(model=doc, views=views, has_sheet_format=False, readback={}, saved_path=path, out_dir=tmp_path,
              _qi=lambda x, _: x, math=NS(CreatePoint=point))


def test_full_sections_survive_split_and_reversed_segment_enumeration(tmp_path, plan):
    ex = drawing(tmp_path)
    identity = plate_identity.record(ex, plan)
    ex.views["front"].GetSection().GetLineInfo = lambda: (
        .2649, .1866, 0, .2571, .1866, 0, .0751, .1866, 0, .0641, .1866, 0)
    plate_identity.verify(ex, list(ex.views.values()), identity, expected=plan)
    lines = identity["saved_section_lines"]
    assert len(lines["front"]["points_mm"]) == 4
    assert lines["left"]["points_mm"][0] == pytest.approx((109.7, 159.0))
    assert lines["left"]["projected_mm"][0] == pytest.approx((109.7, 165.0))


@pytest.mark.parametrize("fault", ["before_save", "other_hole", "shifted", "skew", "short", "hidden_offset",
                                   "wrong_view", "wrong_parent", "label", "reversed", "partial", "surface",
                                   "parent_moved", "both_moved", "empty", "truncated", "nan"])
def test_wrong_native_section_blocked_without_changing_model_or_view_names(tmp_path, plan, fault):
    ex = drawing(tmp_path)
    sec = ex.views["left"].GetSection()
    if fault == "before_save":
        sec.GetLineInfo = lambda: (.1106, .159, 0, .1106, .2142, 0)
        with pytest.raises(OpFailed, match="section B"):
            plate_identity.record(ex, plan)
        return
    identity = plate_identity.record(ex, plan)
    if fault in ("shifted", "other_hole", "both_moved"):
        x = .1097 + (.0736 if fault == "other_hole" else .0001)
        sec.GetLineInfo = lambda: (x, .159, 0, x, .2142, 0)
    if fault in ("both_moved", "parent_moved"):
        ex.views["top"].ModelToViewTransform = (.1646, .1866, .8)
    if fault == "wrong_parent":
        sec.GetView = lambda: ex.views["iso"]
    if fault == "wrong_view":
        sec.GetSectionView = lambda: ex.views["front"]
    if fault == "label":
        sec.GetLabel = lambda: "A"
    if fault == "reversed":
        sec.GetReversedCutDirection = lambda: True
    if fault == "partial":
        sec.GetPartialSection = lambda: True
    if fault == "surface":
        sec.GetDisplayOnlySurfaceCut = lambda: True
    if fault == "skew":
        sec.GetLineInfo = lambda: (.1097, .159, 0, .1097015, .2142, 0)
    if fault == "short":
        sec.GetLineInfo = lambda: (.1097, .181, 0, .1097, .2142, 0)
    if fault == "hidden_offset":
        sec.GetLineInfo = lambda: (.1097, .159, 0, .1097, .18, 0, .1106, .19, 0, .1097, .2142, 0)
    if fault == "empty":
        sec.GetLineInfo = lambda: ()
    if fault == "truncated":
        sec.GetLineInfo = lambda: (.1097, .159, 0, .1097, .2142)
    if fault == "nan":
        sec.GetLineInfo = lambda: (.1097, .159, 0, float("nan"), .2142, 0)
    with pytest.raises(OpFailed, match="section"):
        plate_identity.verify(ex, list(ex.views.values()), identity, expected=plan)
