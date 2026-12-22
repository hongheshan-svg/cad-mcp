import copy
import math
import re

import pytest

from cadmcp.contact_passages import bind_paths, extend_panel, thread_panel
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.step_shoulders import measure_step_shoulders
from cadmcp.row_registration import PassageTrial, PatternGauge, ThreadTrial, _gauge


def pierced(path, *, depth=12.75, angle=118, thickness=13.5):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Pnt, gp_Dir, gp_Ax2
    from test_module_board import _write
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-23, -17, 0), 46, 34, thickness).Shape()
    level = thickness-depth
    cap = 2.3/math.tan(math.radians(angle/2))
    for x in (-9.5, 9.5):
        for k in (1, -1):
            def axis(z):
                return gp_Ax2(gp_Pnt(x, 0, z), gp_Dir(0, 0, 1), gp_Dir(k, 0, 0))

            for tool in [BRepPrimAPI_MakeCylinder(axis(level), 2.3, depth+1, math.pi),
                         BRepPrimAPI_MakeCone(axis(level-cap), 0, 2.3, cap, math.pi)]:
                shape = BRepAlgoAPI_Cut(shape, tool.Shape()).Shape()
    _write(path, shape)
    return path.read_bytes()


def test_conical_exit_is_distinct_from_closed_tip_and_cylinder(tmp_path):
    data = pierced(tmp_path/"slab.step")
    study = measure_step_shoulders(data)
    assert len(study["point_exits"]) == 2
    assert not study["blind_pilots"] and not study["plane_to_plane_bores"]
    first, other = study["point_exits"]
    assert first["straight_depth_mm"] == 12.75 and first["cone_depth_mm"] == pytest.approx(.75)
    assert first["included_angle_deg"] == pytest.approx(118)
    assert first["exit_diameter_mm"] == pytest.approx(4.6-1.5*math.tan(math.radians(59)))
    assert first["axial_depth_mm"] == 13.5 and first["exit_center_mm"][2] == 0
    closed = measure_step_shoulders(pierced(tmp_path/"closed.step", depth=9.8))
    assert not closed["point_exits"]
    for face in (first["cone_faces"][0], first["exit_face"]):
        raw = re.search(rb"#%d\s*=\s*ADVANCED_FACE\([^;]+;" % face, data).group(0)
        flipped = raw.replace(b".F.", b".T.") if b".F." in raw else raw.replace(b".T.", b".F.")
        bad = measure_step_shoulders(data.replace(raw, flipped))
        assert first not in bad["point_exits"]
    mismatch = re.sub(rb"(CONICAL_SURFACE\([^;]*,)[0-9.]+\);", rb"\g<1>1.01);", data, count=1)
    assert len(measure_step_shoulders(mismatch)["point_exits"]) == 1


def test_only_join_identified_full_paths():
    face = dict(identified_shoulder=False, rim_edges=[4, 5], rim_center_mm=(0, 0, 0), pilot_diameter_mm=4.6)
    opposite = dict(face, rim_edges=[6, 7], rim_center_mm=(0, 0, 16.5))
    mate = dict(plane_to_plane_bores=[(opposite, face)])
    target = dict(face, rim_edges=[1, 2], rim_center_mm=(0, 0, 13.5), inward=(0, 0, -1),
                  axial_depth_mm=13.5, exit_center_mm=(0, 0, 0))
    rims = [dict(seat_edges=[[1, 2]], member_edges=[4, 5])]
    seat = dict(point_exits=[target])

    def join(dx=0):
        return bind_paths(rims, translate(dx, 0, 13.5), mate, seat)

    path, = join()
    assert path["empty_path_length_mm"] == 30 and not path["seal_verified"] and not path["pin_verified"]
    assert not join(.1)
    opposite["identified_shoulder"] = True
    assert not join()
    opposite["identified_shoulder"] = False
    target["inward"] = (0, 0, 1)
    assert not join()
    target["inward"] = (0, 0, -1)
    seat["point_exits"].append(target)
    assert not join()


def test_export_check_rejects_different_exit_even_when_mouth_and_depth_agree(tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.step_pair import _read
    from cadmcp.module_board import _check_board

    built = _read(pierced(tmp_path/"trial.step"))
    passages = dict(centers_mm=[[-9.5, 0], [9.5, 0]], diameter_mm=4.6, straight_depth_mm=12.75,
                    exit_diameter_mm=4.6-1.5*math.tan(math.radians(59)))
    assert _check_board(built, 46, 34, 13.5, 3.3, [], passages=passages)["matched"]
    passages["exit_diameter_mm"] += .1
    assert not _check_board(built, 46, 34, 13.5, 3.3, [], passages=passages)["matched"]


def _trial():
    plate = PatternGauge(part_no="Trial", material="AL6061", surface_treatment="无", thickness_mm=13.5,
                         margin_mm=12, min_web_mm=6)
    spec = PassageTrial(basis="drawing and model", diameter_mm=4.6, straight_depth_mm=12.75,
                        included_angle_deg=118, diameter_deviations_mm=(0, .024))
    panel = _gauge(plate, 10, 40, 40, 3.3, None, "Test", "T2", contact=True)
    panel.update(station_pitch_mm=80, stations=5)
    rows = []
    for x in (0, 80, 160):
        paths = [dict(contact_mm=(x, y, 13.5), seat=dict(pilot_diameter_mm=4.6, straight_depth_mm=12.75,
                     axial_depth_mm=13.5, included_angle_deg=118, exit_center_mm=(x, y, 0))) for y in (-8.5, 8.5)]
        rows.append(dict(omitted_rims=[{}, {}], open_paths=paths))
    return dict(matches=rows, panel=panel, local_to_contact=translate(0, 0, -13.5)), spec, plate


def test_trial_two_columns_repeat_and_sheet_expands():
    out, spec, stock = _trial()
    extend_panel(out, spec, stock, None)
    panel = out["panel"]
    assert panel["issues"] == [] and not panel["production_release"]
    assert panel["sheet_checks"][0]["blockers"] == ["D018"]
    assert panel["job"]["drawing"]["sheet"] == "A2"
    feature = panel["job"]["part"]["features"][-1]
    assert feature["drill_point_breakthrough"] and feature["depth"] == 12.75
    assert len(feature["positions"]) == 10
    assert feature["diameter_tolerance"]["upper"] == .024
    assert panel["passages"]["exit_diameter_mm"] == pytest.approx(4.6-1.5*math.tan(math.radians(59)))

    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part

    part = resolve_part(PartSpec(**panel["job"]["part"]))
    sheet = DrawingSpec(**dict(panel["job"]["drawing"], part_left_reserve_mm=25))
    plan = plan_part_drawing(sheet, part)
    ops = compile_drawing(plan, "Test.SLDPRT")
    picks, = [op.args["pts"] for op in ops if op.op == "overall_dimension" and op.args["ref"] == "overall_z"]
    boundary, = [op.args["points"] for op in ops if op.op == "broken_out_section"]
    assert picks[0][0] == picks[1][0] < min(x for x, _ in boundary)
    assert picks[1][1]-picks[0][1] == pytest.approx(13.5)


def test_never_automatically_copy_different_or_incomplete_seat():
    out, spec, stock = _trial()
    missing = copy.deepcopy(out)
    missing["matches"][0]["open_paths"].pop()
    extend_panel(missing, spec, stock, None)
    assert missing["panel"]["issues"] == ["unconfirmed_point_exit_pair"]
    for target in (dict(included_angle_deg=90), dict(axial_depth_mm=15), dict(exit_center_mm=(160, -8.4, 0))):
        changed = copy.deepcopy(out)
        changed["matches"][-1]["open_paths"][0]["seat"].update(target)
        extend_panel(changed, spec, stock, None)
        assert changed["panel"]["issues"] == ["unconfirmed_point_exit_pair"]
    stock.min_web_mm = 12.5
    extend_panel(out, spec, stock, None)
    assert out["panel"]["issues"] == ["passage_web"]


def test_tap_major_diameter_governs_web_and_preserves_independent_passages():
    out, spec, stock = _trial()
    extend_panel(out, spec, stock, None)
    out["mounting_sites"] = [dict(drill_diameter_mm=3.3, clearance_diameter_mm=4.5)]
    trial = ThreadTrial(basis="explicit mounting trial", size="M4")
    original = copy.deepcopy(out["panel"]["job"]["part"]["features"][-1])
    narrow = copy.deepcopy(out)
    thread_panel(narrow, trial, stock.model_copy(update={"min_web_mm": 10.1}))
    assert narrow["panel"]["issues"] == ["thread_web"]
    thread_panel(out, trial, stock)
    panel = out["panel"]
    assert panel["web_mm"] == 10 and panel["thread"]["count"] == 20
    grid, extra = panel["job"]["part"]["features"]
    assert grid["type"] == "tapped" and extra == original
