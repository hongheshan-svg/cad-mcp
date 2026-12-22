"""Repeated stations must keep explicit roles, including identical fasteners."""
import io

import pytest

from cadmcp.learn.step_leaf import _Index
from cadmcp.learn.step_review import review_rigid_groups, review_step
from cadmcp.learn.step_rigid_groups import compare_groups
from cadmcp.learn.step_structure import _entities
from test_step_occurrence_identity import _scene


def _stations():
    data = _scene().replace(b"'post',(#73,#74)", b"'post',(#73,#74,#76,#77)")
    data = data.replace(b"#66=DIRECTION('',(0.,0.,2.))", b"#66=DIRECTION('',(0.,0.,1.))")
    data = data.replace(b"ADVANCED_BREP_SHAPE_REPRESENTATION('pin',(#75,#200)",
                        b"SHAPE_REPRESENTATION('pin',(#75)")
    extra = [
        "#76=AXIS2_PLACEMENT_3D('',#86,#66,#67)",
        "#77=AXIS2_PLACEMENT_3D('',#87,#66,#67)",
        "#86=CARTESIAN_POINT('',(4.,0.,4.))",
        "#87=CARTESIAN_POINT('',(20.,0.,4.))",
        "#2010=AXIS2_PLACEMENT_3D('',#85,#66,#67)",
        "#211=ADVANCED_BREP_SHAPE_REPRESENTATION('',(#2010,#200),#61)",
        "#212=MANIFOLD_SURFACE_SHAPE_REPRESENTATION('',(#75,#250),#61)",
        "#213=SHAPE_REPRESENTATION_RELATIONSHIP('','',#53,#211)",
        "#214=SHAPE_REPRESENTATION_RELATIONSHIP('','',#53,#212)",
        "#250=SHELL_BASED_SURFACE_MODEL('',(#201))",
        "#4=PRODUCT_DEFINITION('', '', #14, #90)",
        "#14=PRODUCT_DEFINITION_FORMATION('', '', #24)",
        "#24=PRODUCT('', 'skeleton', $, (#91))",
        "#34=PRODUCT_DEFINITION_SHAPE('','',#4)",
        "#44=SHAPE_DEFINITION_REPRESENTATION(#34, #54)",
        "#54=SHAPE_REPRESENTATION('',(#75),#61)",
    ]
    for n, label, parent, child, axis in ((130, "a", 2, 3, 76), (140, "b", 2, 3, 77), (150, "skel", 1, 4, 71)):
        extra.extend([
            f"#{n}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('{label}','',$,#{parent},#{child},$)",
            f"#{n+1}=PRODUCT_DEFINITION_SHAPE('','',#{n})",
            f"#{n+2}=ITEM_DEFINED_TRANSFORMATION('',$,#{axis},#75)",
            f"#{n+3}=(REPRESENTATION_RELATIONSHIP('','',#{50+parent},#{50+child})"
            f"REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#{n+2})SHAPE_REPRESENTATION_RELATIONSHIP())",
            f"#{n+4}=CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#{n+3},#{n+1})",
        ])
    return data.replace(b"DATA;", b"DATA;" + (";".join(extra) + ";").encode())


def _groups():
    return {k: {role: [k, role] for role in ("pin", "a", "b")} for k in ("left", "right")}


def test_surface_and_skeleton_leave_solid_evidence_without_approving_geometry(tmp_path):
    file = tmp_path/"stations.stp"
    raw = _stations()
    file.write_bytes(raw)
    report = review_rigid_groups(file, _groups(), reference="left", anchor="pin")
    assert report["passed"] and report["checked"] == 6 and not report["unassigned_same_definitions"]
    assert not report["geometry_verified"] and not report["production_release"]
    assert report["groups"]["right"]["roles"]["a"]["unverified_surface"] == "#212"
    assert report["unresolved_leaves"][0]["identifiers"] == ["skel"]
    index = _Index(io.BytesIO())
    for _ in _entities(raw, _visit=index.add):
        pass
    with pytest.raises(ValueError, match="mixed solid and surface"):
        index.extract(index.spool.getvalue(), 3)
    file.write_bytes(raw.replace(b"#2010=AXIS2_PLACEMENT_3D('',#85", b"#2010=AXIS2_PLACEMENT_3D('',#86"))
    assert review_step(file, poses=True)["occurrence_identity"]["status"] == "unresolved"


def test_same_role_exchange_between_two_stations_is_reported(tmp_path):
    file = tmp_path/"three.stp"
    data = _stations().replace(b"'root',(#71,#72)", b"'root',(#71,#72,#78)")
    file.write_bytes(data.replace(b"DATA;", b"""DATA;
#78=AXIS2_PLACEMENT_3D('',#88,#66,#67);
#88=CARTESIAN_POINT('',(90.,0.,0.));
#160=NEXT_ASSEMBLY_USAGE_OCCURRENCE('third','',$,#1,#2,$);
#161=PRODUCT_DEFINITION_SHAPE('','',#160);
#162=ITEM_DEFINED_TRANSFORMATION('',$,#78,#73);
#163=(REPRESENTATION_RELATIONSHIP('','',#51,#52)REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#162)SHAPE_REPRESENTATION_RELATIONSHIP());
#164=CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#163,#161);
"""))
    groups = _groups()
    groups["third"] = {role: ["third", role] for role in groups["left"]}
    groups["right"]["b"], groups["third"]["b"] = groups["third"]["b"], groups["right"]["b"]
    result = review_rigid_groups(file, groups, reference="left", anchor="pin")
    assert result["failed"] == 2
    assert result["groups"]["right"]["roles"]["b"]["exchange_group"] == "third"
    assert result["groups"]["third"]["roles"]["b"]["exchange_group"] == "right"


@pytest.mark.parametrize("case", ["swap", "offset", "rotate", "different", "duplicate", "skeleton"])
def test_rigid_groups_are_not_reassigned_by_proximity(tmp_path, case):
    file = tmp_path/"stations.stp"
    file.write_bytes(_stations())
    report = review_step(file, poses=True)
    groups = _groups()
    rhs = groups["right"]
    if case in ("duplicate", "skeleton"):
        rhs["a"] = rhs["b"] if case == "duplicate" else ["skel"]
        with pytest.raises(ValueError, match="unresolved or reused"):
            compare_groups(report, groups, reference="left", anchor="pin")
        return
    member = next(r for r in report["occurrence_identity"]["leaves"] if r["identifiers"] == rhs["a"])
    if case == "swap":
        rhs["a"], rhs["b"] = rhs["b"], rhs["a"]
    elif case == "offset":
        member["matrix_mm"][0][3] += .25
    elif case == "rotate":
        for row in member["matrix_mm"][:3]:
            row[0], row[1] = row[1], -row[0]
    else:
        member["brep_sha256"] = "0"*64
    result = compare_groups(report, groups, reference="left", anchor="pin")
    a, b = (result["groups"]["right"]["roles"][role] for role in ("a", "b"))
    assert not result["passed"] and result["failed"] == (2 if case == "swap" else 1)
    if case == "swap":
        assert a["exchange_candidate"] == "b" and b["exchange_candidate"] == "a"
        assert a["distance_mm"] == pytest.approx(16.)
    elif case == "different":
        assert a["issues"] == ["different_definition"]
    elif case == "rotate":
        assert a["angle_deg"] == pytest.approx(90.)
    else:
        assert "exchange_candidate" not in a and a["distance_mm"] == pytest.approx(.25)
