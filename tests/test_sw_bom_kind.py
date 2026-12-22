from types import SimpleNamespace

import pytest

from cadmcp import bom_export as bx
from cadmcp.adapters.solidworks.compile import compile_assembly, compile_part
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.native_bom import NativeBomOccurrence, build_bom, classified_properties, part_bom_kind


def plate(category, **properties):
    return PartSpec(name="Pad", part_no="P1", title="垫板", material="AL6061", category=category,
                    properties=properties,
                    base=dict(type="extrude", profile=dict(shape="rect", width=45, height=30), thickness=6))


@pytest.mark.parametrize("category,kind", [("machined", "part"), ("purchased", "purchased"),
                                          ("standard", "standard")])
def test_generated_part_category_roundtrip(svc, tmp_path, category, kind):
    spec = plate(category, Vendor="Example")
    ops = compile_part(spec, resolve_part(spec))
    props, = [op.args["properties"] for op in ops if op.op == "set_custom_properties"]
    assert props["Category"] == category and props["Vendor"] == "Example"
    assert props["CADMCP_BOM_KIND"] == kind
    native = NativeBomOccurrence(tmp_path / "Pad.SLDPRT", "part", "Pad-1", "Default", props)
    tree, _, issues = build_bom(native, bx.Coder())
    assert not issues and tree.kind == kind
    svc.change_begin("Check")
    svc.build(spec)
    registered = svc._bom_node("part:Pad")
    assert registered.kind == tree.kind
    assert registered.vendor == tree.vendor == "Example"
    svc.build(AssemblySpec(name="Unit", part_no="U1", title="组件",
                           components=[dict(id="pad", source="part:Pad")]))
    assembly = svc._models()["Unit"].resolved
    assert assembly.instances[0].source.kind == "part"
    assert assembly.bom()[0]["kind"] == kind
    rows = bx.multilevel(svc._bom_node("asm:Unit"), bx.Coder())
    purchases = bx.purchase(bx.summary(rows))
    if kind == "part":
        assert not purchases
    else:
        line, = purchases
        assert (line["kind"], line["vendor"], line["total_qty"]) == (kind, "Example", 1)
    assert bool(bx.raw_materials(rows)[0]) == (kind == "part")


@pytest.mark.parametrize("category", ["casting", "weldment", "sheet_metal"])
def test_manufactured_categories(category):
    assert part_bom_kind(category) == "part"


def test_assembly_identity_and_alias():
    spec = SimpleNamespace(part_no="A", title="Unit", name="Unit", parameters={}, components=[],
                           properties={"cadmcp bom kind": " ASSEMBLY "})
    ops = compile_assembly(spec, SimpleNamespace(instances=[]), {})
    props, = [op.args["properties"] for op in ops if op.op == "set_custom_properties"]
    assert props == {"PartNo": "A", "Description": "Unit", "CADMCP_BOM_KIND": "assembly"}
    assert spec.properties == {"cadmcp bom kind": " ASSEMBLY "}


def test_conflicting_overrides_are_not_silently_applied():
    spec = plate("standard", CADMCP_BOM_KIND="part")
    with pytest.raises(CadError, match="conflicts"):
        compile_part(spec, resolve_part(spec))
    with pytest.raises(CadError, match="conflicts"):
        classified_properties({"CadMcpBomKind": "part"}, "assembly")
    with pytest.raises(CadError):
        part_bom_kind("unknown")


def test_external_unclassified_still_warns(tmp_path):
    occurrence = NativeBomOccurrence(tmp_path / "Old.SLDPRT", "part", "Old-1", "A",
                                     {"PartNo": "P2", "Category": "machined"})
    tree, _, issues = build_bom(occurrence, bx.Coder())
    assert tree.kind == "native_part" and any(i["rule"] == "B007" for i in issues)


def test_rejected_native_write():
    props = SimpleNamespace(Add3=lambda *args: 1)
    ex = SimpleNamespace(c=SimpleNamespace(swCustomInfoText=30, swCustomPropertyReplaceValue=2),
                         model=SimpleNamespace(Extension=SimpleNamespace(CustomPropertyManager=lambda _: props)),
                         _k=lambda _, default: default)
    with pytest.raises(OpFailed, match="CADMCP_BOM_KIND"):
        SwExecutor.op_set_custom_properties(ex, {"CADMCP_BOM_KIND": "part"})
