"""SolidWorks translation of a tube section and independent near-wall cuts."""
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.errors import CAPABILITY_UNSUPPORTED, CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.part import GridPattern
from cadmcp.ir.resolve import resolve_part


def tube():
    return PartSpec.model_validate(dict(
        name="Tube", part_no="P1", title="Tube", material="Q235", tube_stock=True,
        base=dict(type="extrude", thickness=1550,
                  profile=dict(shape="rect", width=50, height=50, corner_radius=5)),
        features=[
            dict(feature="pocket", name="Bore", face="top", depth="through",
                 profile=dict(shape="rect", width=42, height=42, corner_radius=1)),
            dict(feature="hole", type="simple", name="Near", face="front", size=7, depth=4.5,
                 positions=[[3, 50], [-3, 1500]]),
            dict(feature="hole", type="simple", name="Far", face="back", size=7, depth=4.5,
                 positions=[[3, 50]]),
        ]))


def args(ops, name):
    return [op.args for op in ops if op.op == name]


def test_nominal_round_sections_and_one_wall_cuts():
    spec = tube()
    ops = compile_part(spec, resolve_part(spec))
    assert not args(ops, "dimension_profile")
    assert not args(ops, "sketch_center_rectangle")
    outer, inner = args(ops, "sketch_rounded_rectangle")
    assert outer == dict(sketch="SK_Base", center=(0, 0), width=50, height=50, radius=5)
    assert inner == dict(sketch="SK_Bore", center=(0, 0), width=42, height=42, radius=1)
    boss, = args(ops, "extrude_boss")
    assert boss["depth"] == 1550 and boss["depth_equation"] is None
    top, front, back = args(ops, "sketch_on_face")
    assert top["plane_coord"] == 1550 and top["ray_dir"] == (0, 0, -1)
    assert front["ray_from"] == (3, -25.5, 50) and front["ray_dir"] == (0, 1, 0)
    assert back["ray_from"] == (3, 25.5, 50) and back["ray_dir"] == (0, -1, 0)
    near, far = args(ops, "sketch_circles")
    assert near["diameter"] == far["diameter"] == 7
    assert near["points"] == [(3, -25, 50), (-3, -25, 1500)]
    assert far["points"] == [(3, 25, 50)]

    # Exercise the production conversion to metres and the blind/through API argument.
    calls = []
    ex = SwExecutor.__new__(SwExecutor)
    ex.c = SimpleNamespace(swEndCondThroughAll=1, swEndCondBlind=0)
    ex.features = {}
    ex._select_sketch = lambda _: None
    ex.model = SimpleNamespace(FeatureManager=SimpleNamespace(
        FeatureCut4=lambda *a: calls.append((a[3], a[5])) or SimpleNamespace()))
    for cut in args(ops, "extrude_cut"):
        ex.op_extrude_cut(**cut)
    assert list(ex.features) == ["Bore", "Near", "Far"]
    assert [end for end, _ in calls] == [1, 0, 0]
    assert [depth for _, depth in calls] == pytest.approx([1.55, .0045, .0045])


@pytest.mark.parametrize(("index", "half_span", "radius"), [(0, .025, .005), (1, .021, .001)])
def test_tube_sketch_has_four_tangent_lines_at_nominal_width(index, half_span, radius):
    spec = tube()
    contour = args(compile_part(spec, resolve_part(spec)), "sketch_rounded_rectangle")[index]
    lines, arcs = [], []
    ex = SwExecutor.__new__(SwExecutor)
    ex.model = SimpleNamespace(SketchManager=SimpleNamespace(
        AddToDB=False, CreateLine=lambda *v: lines.append(v) or object(),
        Create3PointArc=lambda *v: arcs.append(v) or object()))
    ex.sketch_ctx = {"plane": "Front Plane"}
    ex.op_sketch_rounded_rectangle(**contour)
    assert len(lines) == len(arcs) == 4
    tangent = half_span - radius
    assert lines[0] == pytest.approx((-tangent, -half_span, 0, tangent, -half_span, 0))
    assert lines[1] == pytest.approx((half_span, -tangent, 0, half_span, tangent, 0))
    for i, line in enumerate(lines):
        assert arcs[i-1][3:6] == line[:3] and line[3:] == arcs[i][:3]


@pytest.mark.parametrize("side", [-1, 1])
def test_tube_must_not_start_on_opposite_inner_wall(side):
    spec = tube()
    entry, = (a for a in args(compile_part(spec, resolve_part(spec)), "sketch_on_face")
              if a["plane_coord"] == side*25)
    # Inside of the opposite wall has the same normal but a different Y.
    y = -side*.021
    hit = SimpleNamespace(Normal=(0, side, 0), GetBox=lambda: (-.02, y, 0, .02, y, 1.55),
                          GetSurface=lambda: SimpleNamespace(IsPlane=lambda: True))
    ex = SwExecutor.__new__(SwExecutor)
    ex.c = SimpleNamespace(swSelFACES=2)
    ex._qi = lambda item, _: item
    ex._close_sketch = lambda: None
    ex.model = SimpleNamespace(ClearSelection2=lambda _: None, Extension=SimpleNamespace(SelectByRay=lambda *_: True),
                               SelectionManager=SimpleNamespace(GetSelectedObject6=lambda *_: hit),
                               GetBodies2=lambda *_: [SimpleNamespace(GetFaces=lambda: [hit])])
    with pytest.raises(OpFailed, match="found no face"):
        ex.op_sketch_on_face(**entry)


@pytest.mark.parametrize("field", ["outer", "inner", "wall_hole", "pattern", "wizard"])
def test_unsupported_tube_drives_and_hole_wizard_stop_before_native_ops(field):
    spec = tube()
    spec.parameters = {"W": 50}
    pocket, hole, _ = spec.features
    if field == "outer":
        spec.base.profile.width = "W"
    elif field == "inner":
        pocket.profile.corner_radius = "W/50"
    elif field == "wall_hole":
        hole.positions = [(3, "W")]
    elif field == "pattern":
        hole.positions = []
        hole.pattern = GridPattern(origin=(3, "W"), nx=1, ny=2, dy=100)
    part = resolve_part(spec)
    with pytest.raises(CadError) as exc:
        compile_part(spec, part, holes_via="wizard" if field == "wizard" else "cut")
    assert exc.value.code == CAPABILITY_UNSUPPORTED


@pytest.mark.parametrize(("index", "actual", "error"), [(0, 1.55, None), (-1, 1.55, "rejected"), (0, 1.5, "depth")])
def test_tube_length_equation_must_be_accepted_and_read_back(index, actual, error):
    spec = tube()
    spec.parameters = {"L": 1550}
    spec.base.thickness = "L"
    boss, = args(compile_part(spec, resolve_part(spec)), "extrude_boss")
    equations = []
    manager = SimpleNamespace(Add2=lambda _, eq, __: equations.append(eq) or index, EvaluateAll=lambda: None)
    ex = SwExecutor.__new__(SwExecutor)
    ex.features = {}
    ex.c = SimpleNamespace(swEndCondBlind=0)
    ex._select_sketch = lambda _: None
    ex.model = SimpleNamespace(FeatureManager=SimpleNamespace(FeatureExtrusion3=lambda *_: SimpleNamespace()),
                               GetEquationMgr=lambda: manager, Parameter=lambda _: SimpleNamespace(SystemValue=actual))
    if error:
        with pytest.raises(OpFailed, match=error):
            ex.op_extrude_boss(**boss)
    else:
        ex.op_extrude_boss(**boss)
    assert equations == ['"D1@Base" = "L"']
