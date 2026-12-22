import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.jaw_trial import prepare_pose
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.step_pair import _bounds, _mounted
from cadmcp.translation_cycle import TranslationCycle, plan_translation_cycle
from test_jaw_fit import drive
from test_translation_cycle import example


def write_step(path, solids):
    from OCP.BRep import BRep_Builder
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Compound

    shape = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(shape)
    for solid in solids:
        builder.Add(shape, solid)
    writer = STEPControl_Writer()
    assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(path)) == IFSelect_RetDone


def example_pose(tmp_path, drive, *, long_tip=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    start = -40 if long_tip else -30
    finger = BRepPrimAPI_MakeBox(gp_Pnt(start, 0, -4), -9-start, 4, 8).Shape()
    for x in (-25, -15):
        axis = gp_Ax2(gp_Pnt(x, -1, 0), gp_Dir(0, 1, 0))
        finger = BRepAlgoAPI_Cut(finger, BRepPrimAPI_MakeCylinder(axis, 1.7, 6).Shape()).Shape()
    origins = dict(Drive=[0]*3, Top=[0, 10.5, 0], Bottom=[0, -14.5, 0], Product=[80, 0, 0])
    product = BRepPrimAPI_MakeBox(1, 1, 1).Shape()
    if long_tip:
        origins["Product"] = [-39, -10.49, -3]
        product = BRepPrimAPI_MakeBox(4, 20.98, 6).Shape()
    end = dict(Base=[2, 0, 0], Up=[2, 1, 0], Down=[2, -1, 0], Part=[2, 0, 0])
    q, s = example(tmp_path, origins, end)
    exports = []
    for k, shapes in zip(origins, [drive, [finger], [finger], [product]]):
        native, step = tmp_path/(k+".SLDPRT"), tmp_path/(k+".step")
        write_step(step, shapes)
        exports.append(dict(native=str(native), native_sha256=_sha256(native), configuration="part",
                            step=str(step), sha256=_sha256(step)))
        s["part_bounds_mm"][k] = [list(sum(_bounds(_mounted(a, translate(*origins[k])[:3])), ())) for a in shapes]
    capture = Path(q["structure"])
    capture.write_text(json.dumps(s), encoding="utf-8")
    q.update(structure_sha256=_sha256(capture), groups={g: [k] for g, k in zip(end, origins)},
             split_parts={"Drive": dict(basis="fixture", body_groups=["Up", "Base", "Down"])},
             gripper_trial=dict(stage="move", prefix="J1", revision="T1", drive="Drive", fingers=["Top", "Bottom"],
                                product="Product", mouth_mm=3, clearance_mm=3.4, exports=exports, close_probe_mm=.05,
                                seat_mode="align_outward", catalog=dict(model="fixture", source="test", stroke_mm=4,
                                                                       unit="symmetric_pair")))
    return q, s


@pytest.fixture
def setup_pose(tmp_path, drive):
    return example_pose(tmp_path, drive)


def plan(q, s):
    return plan_translation_cycle(q, s, lambda ref: Path(ref.step).read_bytes())["gripper_trial"]


def test_source_seating_and_trial_do_not_double_count_housing(setup_pose):
    q, s = setup_pose
    spec = q["gripper_trial"]
    spec["seat_mode"] = "as_saved"
    raw = plan(q, s)
    assert "finger_seat_not_verified" in raw["pose_blockers"] and "assembly" not in raw
    spec["seat_mode"] = "align_outward"
    r = plan(q, s)
    assert not r["pose_blockers"] and len(r["pairs"]) == 15
    assert r["seating"]["slider_offset_mm"] == .5 and r["seating"]["trial"]["seated"]
    assert r["initial_body_shifts_mm"] == [[0, .5, 0], [0]*3, [0, -.5, 0]]
    assert sorted(b["dy_mm"] for b in r["drive_copy"]["bodies"]) == [-1.5, 0, 1.5]
    assert r["stroke"]["remaining_nominal_mm"] == .5
    assert r["stroke"]["issues"] == ["opening_limit_not_verified"]
    assert not r["motion_authorized"] and not r["production_release"]
    assert r["drawing"]["title_block"]["designer"] == "AI"
    base, = [c for c in r["assembly"]["components"] if c["source"] == "file:ContactDrive.SLDPRT"]
    assert base["place"]["offset"] == [2, 0, 0]
    spec.update(pose_at="start")
    spec["catalog"].update(available_mm=1.2, available_basis="measured")
    start = plan(q, s)
    assert start["stroke"]["selected_per_jaw_mm"] == .5
    assert "insufficient_available_opening" in start["pose_blockers"]
    spec["catalog"]["stroke_mm"] = 2.5
    assert "exceeds_nominal_stroke" in plan(q, s)["pose_blockers"]


@pytest.mark.parametrize("up,error", [([2, 1.1, 0], "symmetric"), ([3, 1, 0], "opening axis")])
def test_reject_wrong_path(setup_pose, up, error):
    q, s = setup_pose
    q["stages"][0]["end_mm"]["Up"] = up
    with pytest.raises(ValueError, match=error):
        plan(q, s)


def test_staging_reopens_checks_all_bodies_and_never_overwrites(tmp_path, setup_pose, drive):
    q, s = setup_pose
    work = tmp_path/"work"
    work.mkdir()
    for f in tmp_path.glob("*.SLDPRT"):
        (work/f.name).write_bytes(f.read_bytes())
    released = []
    session = SimpleNamespace(target_id="test", root=tmp_path, work=work, log=lambda *a: None)
    moved = drive

    def build(source, copy, spec):
        assert source.read_bytes() == b"Drive"
        copy.write_bytes(b"trial")
        return dict(sha256=_sha256(copy))

    def export(path, config, step):
        assert config == "part"
        if path.name == "ContactDrive.SLDPRT":
            write_step(step, moved)
        else:
            step.write_bytes((tmp_path/(path.stem+".step")).read_bytes())

    adapter = SimpleNamespace(single_project=lambda: nullcontext(77), project_memory=lambda pid: nullcontext(),
                              release_project_references=released.append, require_idle_readback=lambda op: None,
                              build_contact_drive=build, export_contact_step=export)
    target = SimpleNamespace(adapter=adapter, lock=nullcontext())
    service = SimpleNamespace(_session=lambda: session, _target=lambda name: target,
                              policy=SimpleNamespace(check_read=lambda path: None),
                              drawing_pool=SimpleNamespace(require_document_headroom=lambda *a, **kw: None))
    request = TranslationCycle(**q)
    dest = work/"ContactDrive.SLDPRT"
    with pytest.raises(CadError, match="unexpected position"):
        prepare_pose(service, request)
    assert not dest.exists() and released == [77]
    moved = [_mounted(a, translate(0, y, 0)[:3]) for a, y in zip(drive, (1.5, 0, -1.5))][::-1]
    result = prepare_pose(service, request)
    assert released == [77, 77] and result["native_sha256"] == _sha256(dest)
    assert result["volume_errors_mm3"]["drive"] == [0]*3
    with pytest.raises(CadError, match="exists"):
        prepare_pose(service, request)
    assert (work/"Drive.SLDPRT").read_bytes() == b"Drive"
