import pytest

from cadmcp.changeset import _sha256
from cadmcp.drill_backing import BackingStudy, plan_backing
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def source(face="top", x=0):
    part = PartSpec(name="TestBlock", title="Test", part_no="P0", material="AL6061",
                    base=dict(type="extrude", thickness=13.5,
                              profile=dict(shape="rect", width=46, height=34, center=[x, 0])),
                    features=[dict(feature="hole", name="Points", face=face, type="simple", size=4.6,
                                   depth=12.75, drill_point_angle=118, drill_point_breakthrough=True,
                                   diameter_tolerance=dict(lower=0, upper=.024),
                                   pilot_depth_tolerance=dict(lower=-.06, upper=.06),
                                   positions=[[x-9.5, 0], [x+9.5, 0]])])
    drawing = DrawingSpec(model=part.name, overall_plus_minus_mm={"z": .05})
    return part, drawing


def choice(t=6.5, d=6.4, cost=10, risk=1, m=1, i=1):
    return dict(thickness_mm=t, relief_diameter_mm=d, total_cost_minor=cost, residual_risk=risk,
                manufacturing_difficulty=m, installation_difficulty=i)


def study(**changes):
    return BackingStudy(**(dict(group="Points", basis="trial", part_no="P1", revision="T1", material="AL6061",
                                surface_treatment="无", cutter_mm=[4.6, 4.624], included_angle_deg=[117, 119],
                                exit_diameter_mm=[1.6, 2.65], increment_mm=.01, tip_error_mm=.02,
                                min_axial_gap_mm=.3, min_radial_gap_mm=.5, min_web_mm=4,
                                axis_error_mm=.3, edge_loss_mm=.3, diameter_pm_mm=.1, thickness_pm_mm=.05,
                                options={"a": choice()}) | changes))


@pytest.mark.parametrize("face, z", [("top", -6.5), ("bottom", 13.5)])
def test_backing_projects_exit_positions_and_controls(face, z):
    part, drawing = source(face, x=3)
    result = plan_backing(part, drawing, study())
    assert result["source_from_backing_mm"] == [3, 0, z]
    assert result["centers_mm"] == [[-9.5, 0], [9.5, 0]]
    assert result["stock_mm"] == [13.45, 13.55]
    assert result["min_nominal_relief_mm"] == 4.35
    assert not result["production_release"] and not result["purchase_authorized"]
    backing = resolve_part(PartSpec(**result["job"]["part"]))
    assert backing.holes[0].through and backing.holes[0].diameter_tolerance == (-.1, .1)
    assert [list(h.uv) for h in backing.holes[0].instances] == result["centers_mm"]
    assert result["job"]["drawing"]["overall_plus_minus_mm"] == {"z": .05}
    assert result["job"]["drawing"]["title_block"]["designer"] == "AI"
    assert result["options"]["a"]["drill"]["point_feed"]["trial"]["back_gap_min_mm"] == 5.74


def test_geometry_before_rank_and_no_silent_price_or_tie_resolution():
    options = dict(thin=choice(t=.8, cost=1), small=choice(d=4.34, cost=1), web=choice(d=15, cost=1),
                   risk=choice(risk=2, cost=2), expensive=choice(cost=12), hard=choice(m=2),
                   awkward=choice(i=2), ok=choice(d=4.35))
    result = plan_backing(*source(), study(options=options))
    assert result["selected"] == "ok"
    assert result["options"]["ok"]["radial_margin_mm"] == 0
    for key, issue in (("thin", "drill_limits"), ("small", "radial_clearance"), ("web", "relief_web")):
        assert result["options"][key]["issues"] == [issue]
    assert [r["criterion"] for r in result["comparison"]["comparisons"]] == result["comparison"]["priority"]
    for cost, status in ((None, "incomplete_comparison"), (10, "tied")):
        out = plan_backing(*source(), study(options={"a": choice(), "b": choice(cost=cost)}))
        assert out["comparison"]["status"] == status and "job" not in out
    assert "job" not in plan_backing(*source(), study(edge_loss_mm=6))


def test_unproven_geometry_or_thickness_not_admitted():
    part, drawing = source()
    for req in (study(group="other"), study(part_no="p0")):
        with pytest.raises(ValueError):
            plan_backing(part, drawing, req)
    with pytest.raises(ValueError):
        plan_backing(part, DrawingSpec(model="wrong"), study())
    with pytest.raises(ValueError):
        plan_backing(part, DrawingSpec(model=part.name), study())
    part.features[0].pilot_depth_tolerance = None
    with pytest.raises(ValueError, match="straight depth limits"):
        plan_backing(part, drawing, study())


def test_backing_advice_only_for_the_matching_operation():
    from cadmcp.design_workflow import advice
    from cadmcp.library import Library

    lib = Library.default()
    plate, _ = source()
    assert "cad_plan_drill_backing" in advice(plate, lib).report()["suggested_tools"]
    backing = PartSpec(**plan_backing(*source(), study())["job"]["part"])
    assert "cad_plan_drill_backing" not in advice(backing, lib).report()["suggested_tools"]
    plate.features[0].pilot_depth_tolerance = None
    assert "cad_plan_drill_backing" not in advice(plate, lib).report()["suggested_tools"]


def test_workpiece_and_relief_step_checked_by_position_and_hash(svc, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from test_contact_passages import pierced
    from test_module_board import _write

    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Trial")
    root = svc._session().work
    src = root/"plate.step"
    pierced(src)
    ref = dict(file=str(src), sha256=_sha256(src))

    def plate(dx):
        piece = BRepPrimAPI_MakeBox(gp_Pnt(-23, -17, 0), 46, 34, 6.5).Shape()
        for x in (-9.5, 9.5+dx):
            tool = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, 0, -1), gp_Dir(0, 0, 1)), 3.2, 8.5)
            piece = BRepAlgoAPI_Cut(piece, tool.Shape()).Shape()
        return _write(root/f"plate-{dx}.step", piece)

    good = study(workpiece=ref, built=plate(0))
    report = server.cad_plan_drill_backing(*source(), good)
    assert report["ok"] and "job" in report
    assert len(report["workpiece_check"]["exits_mm"]) == 2
    assert report["export_check"]["overlap_mm3"] == 0
    reliefs = report["export_check"]["reliefs"]
    assert reliefs["nominal_gaps_mm"] == pytest.approx([1.575, 1.575])
    assert reliefs["worst_gap_mm"] == pytest.approx(1.525)
    workpiece, backing = root/"TestBlock.SLDPRT", root/"DrillBacking.SLDPRT"
    workpiece.write_bytes(b"workpiece")
    backing.write_bytes(b"backing")
    fit = dict(part_no="P2", revision="T1",
               workpiece=dict(file=workpiece.name, sha256=_sha256(workpiece)),
               backing=dict(file=backing.name, sha256=_sha256(backing)))
    paired = study(workpiece=ref, built=good.built, assembly=fit)
    trial = server.cad_plan_drill_backing(*source(), paired)["assembly_trial"]
    from cadmcp.ir import AssemblySpec

    asm = AssemblySpec(**trial["assembly"])
    drawing = DrawingSpec(**trial["drawing"])
    assert [c.source for c in asm.components] == ["file:TestBlock.SLDPRT", "file:DrillBacking.SLDPRT"]
    assert [c.place.mode for c in asm.components] == ["fixed", "offset_csys"]
    assert asm.components[1].place.offset == (0, 0, -6.5)
    assert drawing.model == asm.name and drawing.bom_table and drawing.balloons
    assert drawing.title_block["designer"] == "AI"
    assert trial["source_sha256"] == {f.name: _sha256(f) for f in (workpiece, backing)}
    no_plate = study(workpiece=ref, assembly=fit)
    assert "both workpiece" in server.cad_plan_drill_backing(*source(), no_plate)["error"]["message"]
    backing.write_bytes(b"changed")
    assert "source changed" in server.cad_plan_drill_backing(*source(), paired)["error"]["message"]
    wrong = server.cad_plan_drill_backing(*source(), study(workpiece=ref, built=plate(.2)))
    assert "job" not in wrong and not wrong["export_check"]["matched"]
    assert not wrong["comparison"]["preferred"]
    part, drawing = source()
    part.features[0].positions[1] = (9.7, 0)
    assert "exactly once" in server.cad_plan_drill_backing(part, drawing, good)["error"]["message"]
    src.write_bytes(b"changed")
    assert "digest" in server.cad_plan_drill_backing(*source(), good)["error"]["message"]
