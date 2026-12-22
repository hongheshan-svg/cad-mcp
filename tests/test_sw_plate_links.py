"""Offline reconstruction of the stored plate equations before and after a native edit."""
import json
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import plate, plate_links, plate_pitch
from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.expr import evaluate
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def fixture(pitch=28, **changes):
    group = dict(name="Centers", feature="hole", type="simple", size="Bore",
                 positions=[(f"Pitch*({factor})/2", 0) for factor in (-3, -1, 1, 3)])
    group.update(changes)
    spec = PartSpec(name="Coupon", material="AL6061", part_no="A01", title="Sample",
                    parameters=dict(Pitch=pitch, Edge=14, Bore=4),
                    base=dict(type="extrude", thickness=5,
                              profile=dict(shape="rect", width="Pitch*3+2*Edge", height=24)),
                    features=[group])
    part = resolve_part(spec)
    ops = compile_part(spec, part)
    return part, {op.op: op.args for op in ops}


def test_pitch_edit_preserves_fixed_datum_and_matches_new_drawing():
    _, ops = fixture()
    holes = ops["hole_sketch_dimensions"]
    assert ops["dimension_profile"]["required"]
    datum, groups, links = json.loads(ops["set_custom_properties"]["properties"][plate.MARKER])
    assert groups == {"Centers": 4} and datum == [-61, -17]
    assert links == ops["verify_plate"]["expected_links"]
    assert len(holes["links"]) == 5
    actions = []
    manager = SimpleNamespace(Add2=lambda pos, eq, solve: actions.append(eq) or 0, EvaluateAll=lambda: None)
    model = SimpleNamespace(GetEquationMgr=lambda: manager)
    ex = SimpleNamespace(_close_sketch=lambda: actions.append("closed"), model=model)
    plate_links.bind(ex, holes["sketch"], holes["links"], holes["links"])
    assert actions.pop(0) == "closed"
    assert actions[0] == '"Hole1Diameter@SK_Centers" = "Bore"'
    for pitch in (28, 30):
        env = dict(Pitch=pitch, Edge=14, Bore=4)
        values = {}
        for eq in actions:
            name, rhs = eq.replace('"', '').split('=')
            values[name.strip()] = evaluate(rhs, env)
        centers = [values[f"Hole{i}U@SK_Centers"] + datum[0] for i in range(1, 5)]
        fresh, _ = fixture(pitch)
        assert centers == [i.xyz[0] for i in fresh.holes[0].instances]
        drawing = plan_part_drawing(DrawingSpec(model="Coupon"), fresh)
        commands = compile_model_drawing(drawing, "Coupon.SLDPRT", fresh, {}, "cut")
        dimension = plate_pitch.planned(commands, fresh)["Centers.pitch"]
        assert dimension["witnesses"] == [[centers[i], 0, 4] for i in (0, -1)]
        assert dimension["value"] == pitch * 3
        assert dimension["prefix"] == f"3×{pitch}(="
        assert evaluate(links["width"], env) == 3 * pitch + 28


def test_bottom_grid_order_and_per_axis_overrides():
    _, ops = fixture(face="bottom", positions=[(0, 8)],
                     pattern=dict(kind="grid", origin=["-Pitch", -6], nx=2, ny=2, dx="Pitch", dy=7),
                     position_overrides={2: [12, None], 4: [None, "Pitch/4"]})
    links = ops["hole_sketch_dimensions"]["links"]
    assert not {"Hole1U", "Hole2U"} & links.keys()
    values = {k: evaluate(v, dict(Pitch=30, Bore=5)) for k, v in links.items()}
    assert values == {"Hole1Diameter": 5, "Hole3U": 61, "Hole4U": 31, "Hole4V": 24.5, "Hole5U": 61}


def test_stale_equations_and_false_positive_signed_distances_are_blocked():
    key = "Hole1U@SK_Centers"
    links = {key: "(-Pitch)-( -61 )", "width": "Pitch*3+28"}
    equations = ['"Pitch" = 30', f'"{key}" = (-"Pitch")-(-61)']
    manager = SimpleNamespace(GetCount=lambda: len(equations), Equation=equations.__getitem__,
                              GlobalVariable=lambda i: i == 0, Value=lambda i: 30)
    dim = SimpleNamespace(SystemValue=.031)
    model = SimpleNamespace(GetEquationMgr=lambda: manager, Parameter=lambda _: dim)
    plate_links.verify(model, links, [-59, 59], .002)
    with pytest.raises(OpFailed, match="width"):
        plate_links.verify(model, links, [-56, 56], .002)
    dim.SystemValue = .033
    with pytest.raises(OpFailed, match="Stale"):
        plate_links.verify(model, links, [-59, 59], .002)
    manager.Value = lambda i: 94
    with pytest.raises(OpFailed, match="invalid"):
        plate_links.verify(model, links, [-155, 155], .002)
    equations.pop()
    with pytest.raises(OpFailed, match="Missing"):
        plate_links.verify(model, links, [-59, 59], .002)
    with pytest.raises(OpFailed, match="metadata"):
        plate.read(SimpleNamespace(), metadata=([-61, -17], {"Centers": 4}), expected_links=links)


def test_missing_and_rejected_bindings_cannot_proceed_to_cut():
    manager = SimpleNamespace(Add2=lambda *_: -1)
    ex = SimpleNamespace(_close_sketch=lambda: None, model=SimpleNamespace(GetEquationMgr=lambda: manager))
    links = {"Hole1U": "Pitch + 2"}
    with pytest.raises(OpFailed, match="missing dimension"):
        plate_links.bind(ex, "SK_Row", links, [])
    with pytest.raises(OpFailed, match="rejected"):
        plate_links.bind(ex, "SK_Row", links, ["Hole1U"])
    metadata = ([-61, -17], {"Row": 1}, {"Hole1U@SK_Row": "Pitch + 2"})
    with pytest.raises(OpFailed, match="directly change"):
        plate.read(ex, overrides={"Hole1U@SK_Row@Coupon.SLDPRT": 32}, metadata=metadata)


@pytest.mark.parametrize("pattern", [
    dict(kind="grid", origin=[-42, 0], nx="Pitch/7", dx="Pitch"),
    dict(kind="circular", radius="Pitch/4", count=4),
])
def test_unlinked_patterns_are_not_presented_as_editable(pattern):
    with pytest.raises(CadError, match="fixed grid counts|explicit positions"):
        fixture(positions=[], pattern=pattern)
