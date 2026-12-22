from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.executor import SwExecutor
from cadmcp.jaw_fit import JawFit, _blank, design_jaws


def test_polygon_segment_pick_bypasses_graphics_radius_and_rejects_ambiguous_hits():
    selected = []

    def edge(y):
        return SimpleNamespace(ConstructionGeometry=False, GetType=lambda: 0,
                               GetStartPoint2=lambda: SimpleNamespace(X=-.004, Y=y),
                               GetEndPoint2=lambda: SimpleNamespace(X=.004, Y=y),
                               Select4=lambda append, _: selected.append((y, append)) or True)
    segments = [edge(.0001), edge(.0002)]
    sk = SimpleNamespace(GetSketchSegments=lambda: segments)
    executor = SwExecutor.__new__(SwExecutor)
    executor.model = SimpleNamespace(Extension=None, SketchManager=SimpleNamespace(ActiveSketch=sk))
    executor.sketch_ctx = {"plane": "Front Plane", "polygon": True}
    executor._qi = lambda raw, _: raw
    executor._k = lambda name, default: default
    assert executor._sketch_pick([0, .2, "seg"], False)
    assert not executor._sketch_pick([0, .15, "seg"], False)
    segments.append(edge(.0002))
    assert not executor._sketch_pick([0, .2, "seg"], True)
    assert selected == [(.0002, False)]


def request(**kw):
    source = dict(native="driver.SLDPRT", native_sha256="0"*64, step="drive.step", sha256="1"*64,
                  configuration="Default")
    return JawFit(**(dict(drive=source, basis="fixture", part_no="Test-1", assembly_no="Test-2",
                          material="AL6061", treatment="none", mouth_mm=3, opening_mm=12,
                          reach_mm=18, shoulder_gap_mm=1, tail_mm=5, width_mm=12, thickness_mm=6,
                          clearance_mm=3.4, seat_mm=6, access_mm=30, web_mm=1, support_mm2=80) | kw))


@pytest.fixture
def drive():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    def slider(y):
        shape = BRepPrimAPI_MakeBox(gp_Pnt(-30, y, -4), 21, 4, 8).Shape()
        for x in (-25, -15):
            axis = gp_Ax2(gp_Pnt(x, y-1, 0), gp_Dir(0, 1, 0))
            shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis, 1.5, 6).Shape()).Shape()
        return shape
    return [slider(6), BRepPrimAPI_MakeBox(gp_Pnt(-8, -16, -8), 40, 32, 16).Shape(), slider(-10)]


@pytest.mark.parametrize("recess", [None, 3])
def test_seat_driven_geometry_and_flip(drive, recess):
    result = design_jaws(request(depth_mm=recess), drive)
    assert result["fit"]["seated"] and not result["issues"]
    assert all(r["shared_face_mm2"] > 120 for r in result["fit"]["sides"])
    assert result["parameters"]["Pitch"] == 10 and result["parameters"]["StepIn"] == 4
    job = result["trial"]
    assert job["part"]["features"][0]["type"] == ("counterbore" if recess else "simple")
    assert job["drawing"]["title_block"]["designer"] == "AI"
    _, minus, plus = job["assembly"]["components"]
    assert minus["place"]["offset"] == [-29, -13, -6]
    assert plus["place"]["offset"] == [-29, 13, 6]
    assert plus["place"]["rotate"] == [180, 0, 0]
    assert not any(result[k] for k in ("production_release", "purchase_authorized", "motion_authorized"))


def test_gap_independent_of_closest_contact_and_wrong_side(drive):
    req = request()
    p = design_jaws(req, drive)["parameters"]
    pad = _blank(p)

    def pose(sign, gap):
        return [[1, 0, 0, -48], [0, -sign, 0, sign*(16+gap)], [0, 0, -sign, 6*sign], [0, 0, 0, 1]]

    obs = dict(basis="saved pose", finger=req.drive, minus=pose(-1, .2), plus=pose(1, 0))
    result = design_jaws(request(observation=obs), drive, pad)
    minus, plus = result["observation"]["sides"]
    assert minus["face_gap_mm"] == pytest.approx(.2) and "seat_gap" in minus["issues"]
    assert plus["shared_face_mm2"] > 120
    assert not result["observation"]["seated"]
    assert result["fit"]["seated"]
    obs["minus"][0][3] += .02
    assert "hole_alignment" in design_jaws(request(observation=obs), drive, pad)["observation"]["sides"][0]["issues"]
    obs["minus"][2][2] = -1
    with pytest.raises(ValueError, match="proper rigid"):
        design_jaws(request(observation=obs), drive, pad)


def test_ambiguous_or_mismatched_driver_is_not_guessed(drive):
    with pytest.raises(ValueError, match="two-hole seat"):
        design_jaws(request(mouth_mm=2.9), drive)
    with pytest.raises(ValueError, match="unambiguous"):
        design_jaws(request(), [drive[0], drive[0], drive[2]])


@pytest.mark.parametrize("changes,issue", [
    (dict(opening_mm=20), "inward_step"), (dict(depth_mm=5.2), "floor"),
    (dict(tail_mm=3.5), "rear"), (dict(seat_mm=10), "between"),
    (dict(support_mm2=200), "fit"), (dict(tail_mm=8), "fit")])
def test_invalid_proposal_withholds_jobs(drive, changes, issue):
    result = design_jaws(request(**changes), drive)
    assert issue in result["issues"] and "trial" not in result


def test_bind_trial_compares_registered_shape_poses_and_exact_interference(drive):
    from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
    from cadmcp.jaw_fit import verify_jaws
    from cadmcp.learn.step_pair import _mounted

    ref = dict(request().drive.model_dump(), native="StepJaw.SLDPRT", native_sha256="2"*64)
    req = request(readback=dict(finger=ref, structure="s.json", structure_sha256="b"*64,
                                interference="i.json", interference_sha256="c"*64,
                                configuration="Main", assembly_sha256="a"*64))
    report = design_jaws(req, drive)
    digests = {"trial.SLDASM": "a"*64, "driver.SLDPRT": "0"*64, "StepJaw.SLDPRT": "2"*64}
    root = dict(path=[], definition="trial.SLDASM|Main")
    parts = [dict(path=[name], definition=file+"|Default") for name, file in
             [("d", "driver.SLDPRT"), ("f2", "StepJaw.SLDPRT"), ("f1", "StepJaw.SLDPRT")]]
    locations = [dict(r, matrix_mm=m) for r, m in zip(parts, [
        identity(), matmul(translate(-29, 13, 6), rotate_xyz(180, 0, 0)), translate(-29, -13, -6)])]
    pose = dict(ok=True, configuration="Main", suppressed=[], native=[root, *parts],
                locations=locations, native_sha256=digests)
    check = dict(ok=True, method="exact", file="trial.SLDASM", native_sha256=digests,
                 references=["StepJaw.SLDPRT", "driver.SLDPRT"], count=0, interferences=[],
                 unconfirmed_interferences=[])
    records = dict(structure=pose, interference=check)
    shape = _mounted(_blank(report["parameters"]), translate(-19, -3, 0)[:3])
    verify_jaws(req, report, drive, shape, records)
    assert report["readback"]["matched"] and report["readback"]["fit"]["seated"]
    wrong = _mounted(_blank(dict(report["parameters"], Toe=16)), translate(-19, -3, 0)[:3])
    stale = design_jaws(req, drive)
    verify_jaws(req, stale, drive, wrong, records)
    assert stale["issues"] == ["finger_geometry"] and "trial" not in stale
    check["method"] = "box"
    with pytest.raises(ValueError, match="exact"):
        verify_jaws(req, report, drive, shape, records)
    check["method"] = "exact"
    locations[-1]["matrix_mm"][1][3] += .01
    with pytest.raises(ValueError, match="placement"):
        verify_jaws(req, report, drive, shape, records)


def test_input_digest_is_checked_before_geometry(tmp_path):
    from cadmcp.errors import CadError
    from cadmcp.gateway.station_input import parallel_jaws
    from cadmcp.policy import Policy

    req = request()
    part = tmp_path/"drive.SLDPRT"
    part.write_text("changed", encoding="utf-8")
    req.drive.native = str(part)
    with pytest.raises(CadError, match="native file changed"):
        parallel_jaws(Policy(tmp_path/"work", tmp_path/"out", read_allow=[tmp_path]), req)
