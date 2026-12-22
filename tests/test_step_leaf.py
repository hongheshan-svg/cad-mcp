import hashlib

import pytest

from cadmcp.learn import step_leaf
from test_step_structure import exchange, item, link


def fixture(tmp_path, extra="", unit=".MILLI.", bodies="#33"):
    data = exchange(item(1, "Root"), item(2, "Leaf #998"), item(3, "Leaf #998"),
                    link(10, 1, 2), link(11, 1, 3),
                    "#900=PRODUCT_DEFINITION_CONTEXT('part',#901,'design');",
                    "#901=APPLICATION_CONTEXT('');",
                    "#30=PRODUCT_DEFINITION_SHAPE('','',#2);",
                    "#31=SHAPE_DEFINITION_REPRESENTATION(#30,#32);",
                    f"#32=ADVANCED_BREP_SHAPE_REPRESENTATION('',({bodies}),#34);",
                    "#33=MANIFOLD_SOLID_BREP('test;#888',#35);",
                    "#35=CLOSED_SHELL('',());",
                    "#34=(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT((#36)));",
                    f"#36=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT({unit},.METRE.));", extra)
    path = tmp_path / "assembly.step"
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def test_extract_only_bound_geometry(tmp_path, monkeypatch):
    path, digest = fixture(tmp_path, "#37=MANIFOLD_SOLID_BREP('',#35);", bodies="#33,#37")

    def measure(count, data):
        assert count == 2 and b"#37=" in data and b"#3=" not in data
        assert b"#10 " not in data and b"test;#888" in data
        assert data.startswith(b"ISO-10303-21;") and data.endswith(b"END-ISO-10303-21;\n")
        return dict(local_size_mm=[1, 2, 3], body_volumes_mm3=[1, 4])

    monkeypatch.setattr(step_leaf, "_measure", measure)
    result = step_leaf.review_leaf_solids(path, ["#2", "#3"], digest)
    first, second = result["solids"]
    assert first["body_volumes_mm3"] == [1, 4] and "unresolved" in second
    assert not result["identity_verified"] and not result["production_release"]


@pytest.mark.parametrize("kwargs", [
    dict(unit=".CENTI."), dict(bodies="#99"), dict(extra="#38=SHAPE_DEFINITION_REPRESENTATION(#30,#32);"),
    dict(bodies="#35"),
])
def test_unresolved_inputs_not_measured(tmp_path, monkeypatch, kwargs):
    path, digest = fixture(tmp_path, **kwargs)
    monkeypatch.setattr(step_leaf, "_measure", lambda *_: pytest.fail("invalid binding"))
    assert step_leaf.review_leaf_solids(path, ["#2"], digest)["solids"][0]["unresolved"]


def test_pinned_definition_scope(tmp_path):
    path, digest = fixture(tmp_path)
    for ids, sha in [(["#1"], digest), (["#2"], "0"*64), (["#2", "#2"], digest), (["#99"], digest)]:
        with pytest.raises(ValueError):
            step_leaf.review_leaf_solids(path, ids, sha)


def test_real_step_solid_measurement_and_count_guard(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(11, 12, 13).Shape(), STEPControl_AsIs)
    path = tmp_path / "box.step"
    writer.Write(str(path))
    result = step_leaf._measure(1, path.read_bytes())
    assert result["body_volumes_mm3"] == pytest.approx([1716])
    assert result["local_size_mm"] == pytest.approx([11, 12, 13])
    with pytest.raises(ValueError, match="solid count"):
        step_leaf._measure(2, path.read_bytes())


def test_real_internal_void_is_subtracted(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    outer = BRepPrimAPI_MakeBox(10, 10, 10).Shape()
    inner = BRepPrimAPI_MakeBox(gp_Pnt(2, 2, 2), 6, 6, 6).Shape()
    writer = STEPControl_Writer()
    writer.Transfer(BRepAlgoAPI_Cut(outer, inner).Shape(), STEPControl_AsIs)
    path = tmp_path / "internal.step"
    writer.Write(str(path))
    data = path.read_bytes()
    assert b"BREP_WITH_VOIDS" in data
    assert step_leaf._measure(1, data)["body_volumes_mm3"] == pytest.approx([784])


@pytest.mark.parametrize("variant", ["valid", "other_axis", "other_context", "ambiguous"])
def test_related_representation_requires_shared_frame_and_context(tmp_path, monkeypatch, variant):
    path, _ = fixture(tmp_path, bodies="#33,#39")
    data = path.read_bytes().replace(b"#30,#32", b"#30,#40")
    axis = 38 if variant == "other_axis" else 39
    context = 36 if variant == "other_context" else 34
    extra = (f"#38=AXIS2_PLACEMENT_3D('',#35,$,$);#39=AXIS2_PLACEMENT_3D('',#35,$,$);"
             f"#40=SHAPE_REPRESENTATION('',(#{axis}),#{context});"
             "#41=SHAPE_REPRESENTATION_RELATIONSHIP('','',#40,#32);")
    if variant == "ambiguous":
        extra += "#42=SHAPE_REPRESENTATION_RELATIONSHIP('','',#40,#32);"
    data = data.replace(b"ENDSEC;END-ISO", extra.encode()+b"ENDSEC;END-ISO")
    path.write_bytes(data)

    def measure(count, subset):
        assert count == 1 and variant == "valid"
        assert all(token in subset for token in (b"#41=", b"#40=", b"#32="))
        return dict(local_size_mm=[2, 2, 2], body_volumes_mm3=[8])

    monkeypatch.setattr(step_leaf, "_measure", measure)
    result = step_leaf.review_leaf_solids(path, ["#2"], hashlib.sha256(data).hexdigest())
    assert ("unresolved" in result["solids"][0]) == (variant != "valid")


@pytest.mark.parametrize("variant", ["matching", "other_scale", "other_precision", "offset", "rotated",
                                     "surface", "mixed", "placement"])
def test_indirect_step_context_equivalence_and_missing_axis(tmp_path, monkeypatch, variant):
    path, _ = fixture(tmp_path)
    data = path.read_bytes().replace(b"#30,#32", b"#30,#40")
    data = data.replace(b"GLOBAL_UNIT_ASSIGNED_CONTEXT", b"GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#49))"
                        b" GLOBAL_UNIT_ASSIGNED_CONTEXT")
    prefix = ".CENTI." if variant == "other_scale" else ".MILLI."
    precision = "0.01" if variant == "other_precision" else "0.001"
    origin = "1.0E-24" if variant == "offset" else "0.0"
    direction = "0.,1.,0." if variant == "rotated" else "1.,0.,0."
    extra = ("#40=SHAPE_REPRESENTATION('',(#41),#42);"
             "#41=AXIS2_PLACEMENT_3D('',#43,#44,#45);"
             "#42=(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#47))"
             " GLOBAL_UNIT_ASSIGNED_CONTEXT((#46)));"
             f"#43=CARTESIAN_POINT('',({origin},0.,0.));"
             "#44=DIRECTION('',(0.,0.,1.));"
             f"#45=DIRECTION('',({direction}));"
             f"#46=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT({prefix},.METRE.));"
             f"#47=UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE({precision}),#46,'','');"
             "#49=UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(0.001),#36,'','');")
    if variant != "placement":
        extra += "#50=SHAPE_REPRESENTATION_RELATIONSHIP('','',#40,#32);"
    if variant == "surface":
        data = data.replace(b"ADVANCED_BREP_SHAPE", b"MANIFOLD_SURFACE_SHAPE")
    if variant == "mixed":
        extra += ("#51=MANIFOLD_SURFACE_SHAPE_REPRESENTATION('',(#35),#42);"
                  "#52=SHAPE_REPRESENTATION_RELATIONSHIP('','',#40,#51);")
    data = data.replace(b"ENDSEC;END-ISO", extra.encode()+b"ENDSEC;END-ISO")
    path.write_bytes(data)

    def measure(count, subset):
        assert variant == "matching" and count == 1
        return dict(local_size_mm=[2, 2, 2], body_volumes_mm3=[8])

    monkeypatch.setattr(step_leaf, "_measure", measure)
    result = step_leaf.review_leaf_solids(path, ["#2"], hashlib.sha256(data).hexdigest())
    reason = result["solids"][0].get("unresolved")
    if variant == "matching":
        assert reason is None
    else:
        expected = {"mixed": "mixed solid", "surface": "surface representation", "placement": "placement only",
                    "rotated": "common frame", "offset": "common frame"}
        assert expected.get(variant, "common context") in reason


def test_context_graph_does_not_follow_cycles_indefinitely():
    records = {1: (None, None, b"CONTEXT(#1)"), 2: (None, None, b"CONTEXT(#2)")}
    assert not step_leaf._same_context(records, 1, 2)
