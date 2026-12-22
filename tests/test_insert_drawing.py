import inspect
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.insert_drawing import insert_layout


def geometry(*, low=False, taper=.8, first=1.3):
    od = [(-2-first, 3.7), (-2, 3.7), (-2, 6.2), (0, 6.2), (0, 4.5), (11, 4.5)]
    bore = [(-2-first, 2.6), (11-taper, 2.6), (11, 3.3)]
    if low:
        bore = [(-2-first, 3.3), (-2-first+taper, 2.6), (11, 2.6)]
    loops = [[(x, s*r) for x, r in od+bore[::-1]] for s in (-1, 1)]
    return dict(outer=od, bore=bore), loops, (5.1, [], 0)


@pytest.mark.parametrize("low", [True, False])
def test_insert_targets(low):
    layout = insert_layout(*geometry(low=low))
    targets = layout["dimensions"]
    assert len(targets) == 9
    assert sorted(round(t["value"], 4) for t in targets) == [.8, 1.3, 2, 5.2, 6.6, 7.4, 9, 12.4, 14.3]
    assert len({t["pos"][0] for t in targets if t.get("prefix")}) == 5
    assert all(t["section_vertices"] for t in targets[2:])
    assert targets[-1]["pts"][1][0] == pytest.approx(89.25 if low else 160.75)


@pytest.mark.parametrize("duplicate", [False, True])
def test_ambiguous_witness(duplicate):
    profiles, loops, cross = geometry()
    if duplicate:
        loops[0].append((11, -3.3))
    else:
        loops[0].remove((11, -3.3))
    with pytest.raises(ValueError, match="section_vertex"):
        insert_layout(profiles, loops, cross)


@pytest.mark.parametrize("options,reason", [
    (dict(taper=.1), "too_short"), (dict(first=2), "ambiguous_dimension")])
def test_unsafe_dimension(options, reason):
    with pytest.raises(ValueError, match=reason):
        insert_layout(*geometry(**options))


def test_vertex_selection_does_not_fall_back_to_edges():
    ex = object.__new__(SwExecutor)
    ex.views = {"front": SimpleNamespace(Name="section")}
    ex.model = SimpleNamespace(ActivateView=lambda name: None, ClearSelection2=lambda all_items: None)
    kinds = []
    ex._select_drawing_entity = lambda view, ref, pt, types, i, arc: kinds.append(types)
    target = insert_layout(*geometry())["dimensions"][-1]
    with pytest.raises(OpFailed):
        ex.op_overall_dimension(view="front", verify_nominal=True, required=True, **target)
    assert kinds == [("VERTEX",)]


def test_complete_insert_plan():
    pytest.importorskip("OCP")
    from cadmcp.adapters.solidworks.hollow_insert import compile_insert
    from cadmcp.hollow_insert import hollow_solid
    import math

    profiles, _, _ = geometry()
    # Derive volume and centroid independently with the CAD kernel.
    from cadmcp.learn.port_body import _cut, _turned
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    mass = GProp_GProps()
    shape = _cut(*(_turned((0, 0, 0), (1, 0, 0), profiles[k]) for k in ("outer", "bore")))
    BRepGProp.VolumeProperties_s(shape, mass, True)
    profiles.update(volume_mm3=mass.Mass(), center_mm=mass.CentreOfMass().Coord())
    plan = compile_insert(SimpleNamespace(part="Sleeve & flange"), profiles, hollow_solid(profiles))
    stage = plan["drawing"]
    assert stage["model"] == plan["operations"][-1]["args"]["name"]+".SLDPRT"
    assert stage["status"] == "offline_planned" and not stage["executed"]
    assert "Sleeve &amp; flange" in stage["preview_svg"]
    export = stage["operations"][-1]["args"]
    assert export["reopen_saved"] and "禁止投产" in export["expected_notes"][1]
    assert [op["op"] for op in stage["operations"][-3:]] == ["verify_turned_dimensions", "save_as", "export"]
    assert math.isclose(stage["section_layout"]["section_x_mm"], 5.1)
    for op in stage["operations"]:
        inspect.signature(getattr(SwExecutor, "op_"+op["op"])).bind(None, **op["args"])
