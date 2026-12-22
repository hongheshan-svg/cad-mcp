"""Pure placement tests using synthetic structures, no local archive required."""
import json

import pytest

from cadmcp.learn import step_placement as step


def test_structure_cli_compares_local_files_and_rejects_missing_inputs(tmp_path, capsys):
    from cadmcp.cli import main

    src, tree = tmp_path / "test.stp", tmp_path / "native.json"
    src.write_bytes(assembly())
    args = ["learn", "step-structure", str(src), "--poses"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["locations"]) == 4 and "structure" not in result
    assert result["root"]["path"] == [] and "matrix_mm" in result["root"]
    assert not result["production_release"]
    tree.write_text(json.dumps(result["exchange"]), encoding="utf-8")
    assert main(args + ["--native", str(tree)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["structure"]["passed"] and set(verified["sha256"]) == {"native", "step"}
    assert main(args + ["--aliases", str(tree)]) == 2
    src.write_bytes(b"partial")
    assert main(args) == 2


def assembly():
    data = ["ISO-10303-21", "HEADER", "FILE_SCHEMA(('CONFIG_CONTROL_DESIGN'))", "ENDSEC", "DATA"]
    for i, name in enumerate(("root", "post", "pin"), 1):
        data.extend([
            f"#{i}=PRODUCT_DEFINITION('', '', #{10+i}, #90)",
            f"#{10+i}=PRODUCT_DEFINITION_FORMATION('', '', #{20+i})",
            f"#{20+i}=PRODUCT('', '{name}', $, (#91))",
            f"#{30+i}=PRODUCT_DEFINITION_SHAPE('','',#{i})",
            f"#{40+i}=SHAPE_DEFINITION_REPRESENTATION(#{30+i}, #{50+i})",
        ])
    data.extend([
        "#51=SHAPE_REPRESENTATION('root',(#71,#72),#61)",
        "#52=SHAPE_REPRESENTATION('post',(#73,#74),#61)",
        "#53=ADVANCED_BREP_SHAPE_REPRESENTATION('pin',(#75),#61)",
        "#60=( LENGTH_UNIT ( ) NAMED_UNIT (*) SI_UNIT (.MILLI., .METRE.) )",
        "#61=(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT((#60)) "
        "REPRESENTATION_CONTEXT('mm', '3D'))",
        "#66=DIRECTION('',(0.,0.,2.))",
        "#67=DIRECTION('',(1.,0.,0.))",
        "#68=DIRECTION('',(0.,1.,0.))",
        "#71=AXIS2_PLACEMENT_3D('',#81,#66,#68)",
        "#72=AXIS2_PLACEMENT_3D('',#82,#66,#67)",
        "#73=AXIS2_PLACEMENT_3D('',#83,#66,#67)",
        "#74=AXIS2_PLACEMENT_3D('',#84,#66,#67)",
        "#75=AXIS2_PLACEMENT_3D('',#85,#66,#67)",
        "#81=CARTESIAN_POINT('not #22',(10., 0., 0.))",
        "#82=CARTESIAN_POINT('',(-1.E1,0.,0.))",
        "#83=CARTESIAN_POINT('',(1.,0.,0.))",
        "#84=CARTESIAN_POINT('',(3.,0.,4.))",
        "#85=CARTESIAN_POINT('',(0.,0.,0.))",
        "#90=PRODUCT_DEFINITION_CONTEXT('part',#92,'design')",
        "#91=PRODUCT_CONTEXT('',#92,'mechanical')",
        "#92=APPLICATION_CONTEXT('mechanical')",
    ])
    # Both representation orders are valid. Parent and child frames need not be at zero.
    for i, (parent, child, first, second, a, b) in enumerate([
        (1, 2, 51, 52, 71, 73), (1, 2, 52, 51, 73, 72), (2, 3, 53, 52, 75, 74),
    ]):
        n = 100 + 10*i
        data.extend([
            f"#{n}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('','',$,#{parent},#{child},$)",
            f"#{n+1}=PRODUCT_DEFINITION_SHAPE('','Placement #{n}',#{n})",
            f"#{n+2}=ITEM_DEFINED_TRANSFORMATION('', $, #{a}, #{b})",
            f"#{n+3}=(REPRESENTATION_RELATIONSHIP('', '', #{first}, #{second}) "
            f"REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#{n+2}) SHAPE_REPRESENTATION_RELATIONSHIP())",
            f"#{n+4}=CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#{n+3}, /* ; */ #{n+1})",
        ])
    return ";\n".join(data + ["ENDSEC", "END-ISO-10303-21", ""]).encode()


def test_parent_rotation_child_offset_and_reuse():
    rows = step.step_placements(assembly())
    assert len(rows) == 5
    assert rows[0]["matrix_mm"] == step.identity()
    assert rows[2] == {
        "definition": "#3", "name": "pin", "path": ["#100", "#120"],
        "matrix_mm": [[0, -1, 0, 10], [1, 0, 0, 2], [0, 0, 1, 4], [0, 0, 0, 1]],
    }
    assert rows[4]["path"] == ["#110", "#120"]
    assert [r[-1] for r in rows[4]["matrix_mm"]] == [-8, 0, 4, 1]


@pytest.mark.parametrize("before,after", [
    (b".MILLI.", b"$"),  # SI metres, even if the context's label says mm
    (b"((#60))", b"((#62))"),  # real mm unit exists but isn't assigned
    (b"((#60))", b"((#60,#60))"),
    (b"CONTEXT(3)", b"CONTEXT(2)"),
    (b"#71, #73", b"#73, #71"),
    (b"#51, #52", b"#53, #52"),
    (b"(#71,#72)", b"(#72)"),
    (b"#81,#66,#68", b"#81,#66,#66"),
    (b"#81,#66,#68", b"#81,#66,$"),
    (b"#81,#66,#68", b"#81,#66,#82"),
    (b"0.,0.,2.", b"0.,0.,0."),
    (b"-1.E1", b"-1.E999"),
    (b"-1.E1", b"-1. E1"),
    (b"10., 0., 0.", b"10., 0., 0., 0."),
    (b"#31, #51", b"#32, #51"),
    (b"#31, #51", b"#31, #52"),
    (b"#103, /* ; */ #101", b"#103, #111"),
    (b"#103, /* ; */ #101", b"#103, #31"),
    (b"CONTEXT_DEPENDENT_SHAPE_REPRESENTATION", b"OTHER"),
    (b"ITEM_DEFINED_TRANSFORMATION", b"OTHER"),
])
def test_incomplete_ambiguous_or_unsupported_frames(before, after):
    data = assembly()
    assert before in data
    with pytest.raises(ValueError):
        step.step_placements(data.replace(before, after, 1))


@pytest.mark.parametrize("budget", ["_MAX_RECORDS", "_MAX_BYTES"])
def test_reject_partial_index(monkeypatch, budget):
    monkeypatch.setattr(step, budget, 8)
    with pytest.raises(ValueError, match="index too large"):
        step.step_placements(assembly())
