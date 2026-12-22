from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.section_floor_dimension import _midplane_witnesses
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def test_column_right_of_midplane_at_reduced_scale():
    model = PartSpec(name="Guide", part_no="G1", title="Guide", material="S45C",
                     base=dict(type="extrude", profile=dict(shape="rect", width=200, height=100), thickness=8),
                     features=[dict(feature="hole", name="Locator", face="top", type="simple",
                                    size=6, depth="through", positions=[[60, -25], [60, 25]])])
    spec = DrawingSpec(model="Guide", scale=.5, sections="none",
                       hole_midplane_offset=dict(hole="Locator", plus_minus_mm=.05, line_y_mm=0))
    part = resolve_part(model)
    plan = plan_part_drawing(spec, part)
    dim, = (d for d in plan.dims if d.ref == "midplane:Locator")
    assert dim.value == 60
    assert dim.extra["projected_edge_points"] == [(60, 25), (0, 25)]
    p1, p2 = dim.extra["sheet_pts"]
    assert p2[0] - p1[0] == pytest.approx(30)
    model.features[0].positions = [(60, -25), (-60, 25)]
    with pytest.raises(CadError, match="one column"):
        plan_part_drawing(spec, resolve_part(model))


def test_native_circle_and_both_centerline_witnesses_are_required():
    def side(x):
        return Obj(GetCurve=lambda: Obj(IsLine=lambda: True),
                   GetStartVertex=lambda: Obj(GetPoint=lambda: (x, .035, .011)),
                   GetEndVertex=lambda: Obj(GetPoint=lambda: (x, -.035, .011)))

    circle = Obj(IsCircle=lambda: True, CircleParams=(-.052, .018, .011, 0, 0, 1, .003))
    center = Obj(kinds=(1, 1), targets=[side(.075), side(-.075)])
    annotation = Obj(kinds=(1, 103), targets=[Obj(GetCurve=lambda: circle), Obj(GetAnnotation=lambda: center)])
    ex = Obj(_qi=lambda raw, kind: raw, _native_annotation_targets=lambda a: a.targets,
             _annotation_entity_types=lambda a: a.kinds)
    display = Obj(GetAnnotation=lambda: annotation)
    target = dict(center_mm=[-52, 18, 11], radius_mm=3, sides_mm=[-75, 75], mid_y_mm=0)

    def verify():
        return _midplane_witnesses(ex, display, target, "midplane:Pin")

    assert [ends[0][0] for ends in verify()] == [-75, 75]
    for key, wrong in (("center_mm", [-52, -18, 11]), ("center_mm", [-52, 18, 3]), ("radius_mm", 4)):
        with pytest.raises(OpFailed, match="wrong hole rim"):
            _midplane_witnesses(ex, display, {**target, key: wrong}, "midplane:Pin")
    center.targets = [side(.06), side(-.06)]
    with pytest.raises(OpFailed, match="plate sides"):
        verify()
    center.targets = []
    with pytest.raises(OpFailed, match="two native side edges"):
        verify()
    annotation.kinds = (1, 1)
    with pytest.raises(OpFailed, match="hole edge and centerline"):
        verify()
