from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.solidworks import assembly_drawing, plate_drawing
from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.detailing import plan_assembly_drawing
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.ir.assembly_resolve import SourceInfo, resolve_assembly
from cadmcp.ir.resolve import Box, ResolvedRef
from cadmcp.native_bom import shared_balloon_children


def test_intersect_by_relative_path_digest_and_configuration():
    a, b = ("a"*64, "one"), ("b"*64, "two")
    first = {"cap-1": a, "body-1": b, "pad-1": a, "pin-1": a}
    second = {"cap-1": a, "body-2": b, "pad-1": (a[0], "other"), "pin-1": b}
    assert shared_balloon_children([first, second]) == ["cap-1"]
    assert not shared_balloon_children([first, second, {}])
    with pytest.raises(ValueError):
        shared_balloon_children([first, {"CAP-1": a, "cap-1": a}])


@pytest.mark.parametrize("bad", ["/cap-1", "cap-1/", "x//y", "../x", "x\\y", " "])
def test_invalid_child_path(bad):
    with pytest.raises(ValueError):
        DrawingSpec(model="station", balloon_children={"product": bad})


def test_child_plan():
    spec = AssemblySpec(name="station", title="Station", part_no="S",
                        components=[dict(id="product", source="file:product", place=dict(mode="fixed"))])

    def info(source):
        return SourceInfo(source, "assembly", "B", "Bottle", None, .01, Box(0, 35, 0, 25, 0, 15),
                          {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0, 0, 0), auto=True)})

    asm = resolve_assembly(spec, info)
    drawing = DrawingSpec(model="station", balloon_children={"product": "cap-1"})
    inventory = {"cap-1": ("a"*64, "default")}
    def auto(other):
        spec = DrawingSpec(model="station", balloon_children={"product": [inventory, other]})
        return plan_assembly_drawing(spec, asm)

    with pytest.raises(CadError):
        auto({})
    plan = auto({**inventory, "pad-1": ("b"*64, "default")})
    assert plan.balloons[0]["child_identity"] == inventory["cap-1"]
    assert plan_assembly_drawing(drawing, asm).balloons[0]["child_path"] == "cap-1"
    ops = compile_model_drawing(plan, "station.SLDASM", asm, {}, "cut")
    op, = [op for op in ops if op.op == "bom_balloons"]
    assert op.args["balloons"][0]["child_path"] == "cap-1"
    assert ops[-1].args["reopen_saved"]
    assert ops[-1].args["print_plan"]["balloon_children"] == {"1": "cap-1"}
    with pytest.raises(CadError):
        plan_assembly_drawing(drawing.model_copy(update={"balloon_children": {"unknown": "cap-1"}}), asm)


@pytest.mark.parametrize("found", ["product-1/cap-1", "product-1/body-1", None])
def test_no_parent_fallback(monkeypatch, found):
    dc = Obj(Component=Obj(Name2="product-1"))
    view = Obj(RootDrawingComponent=Obj(GetChildren=lambda: [dc]), Name="front")
    model = Obj(ActivateView=lambda name: True, ClearSelection2=lambda flag: None,
                Extension=Obj(CreateBalloonOptions=Obj))
    ex = Obj(model=model, views={"front": view}, _qi=lambda x, _: x, _k=lambda k, v: v,
             _comp_keys=lambda x: {"product"}, readback={}, _read_balloons=lambda v: ["1"])

    def place(ex, views, target, *args, exact, identity):
        assert exact and target == "product-1/cap-1"
        return dict(instance=found) if found else None

    monkeypatch.setattr(assembly_drawing, "place_balloon_in_visible_view", place)
    b = dict(keys=["product"], instance="product", child_path="cap-1", item=1, pos=[.1, .1])
    if found == "product-1/cap-1":
        assert SwExecutor.op_bom_balloons(ex, "front", [b])["placed"] == [1]
        assert ex.readback["balloon_children"] == {"1": found}
    else:
        with pytest.raises(OpFailed):
            SwExecutor.op_bom_balloons(ex, "front", [b])


def test_saved_balloon_must_retain_exact_owner(monkeypatch):
    rows = [dict(item="3", occurrences=["product-1/cap-1"])]
    monkeypatch.setattr(plate_drawing, "visible_bom_balloons", lambda ex, sheet, check: rows)
    ex = Obj(model=Obj(GetViews=lambda: [[]]), _qi=lambda x, _: x)
    args = ex, {"3": "cap-1"}, {"3": "product-1/cap-1"}
    assembly_drawing.verify_child_balloons(*args)
    for targets in [[], ["product-2/cap-1"], ["product-1/body-1"], ["product-1/cap-1", "other"]]:
        rows[0]["occurrences"] = targets
        with pytest.raises(OpFailed):
            assembly_drawing.verify_child_balloons(*args)


def test_child_identity_requires_the_loaded_saved_file(tmp_path):
    import hashlib

    part = tmp_path / "cap.SLDPRT"
    part.write_bytes(b"cap")
    doc = Obj(GetPathName=lambda: str(part), GetSaveFlag=lambda: False)
    owner = Obj(GetModelDoc2=lambda: doc, GetPathName=doc.GetPathName, ReferencedConfiguration="v1")
    ex = Obj(_qi=lambda obj, _: obj)
    identity = hashlib.sha256(b"cap").hexdigest(), "v1"
    assembly_drawing.verify_child_identity(ex, owner, identity)
    with pytest.raises(OpFailed):
        assembly_drawing.verify_child_identity(ex, owner, (identity[0], "v2"))
    part.write_bytes(b"different")
    with pytest.raises(OpFailed):
        assembly_drawing.verify_child_identity(ex, owner, identity)
