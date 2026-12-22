"""A free-floating finger or a stale product cannot prove simultaneous touch."""
import pytest
from pydantic import ValidationError

from cadmcp.adapters.solidworks.jaw_poses import _body_moves
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.jaw_contact import verify_contact
from cadmcp.jaw_fit import JawFit, _expected_finger, design_jaws
from cadmcp.learn.step_pair import _mounted
from test_jaw_fit import drive
from test_jaw_land import ribbed, setup
from test_jaw_pickup import box, study


def request(land=False):
    data = (setup() if land else study()).model_dump()
    source = data["pickup"]["products"]["case"]["source"]
    source["native"] = "part.SLDPRT"
    source["native_sha256"] = "4"*64
    readback = dict(product=source, configuration="Main", assembly_sha256="a"*64,
                    drive=dict(source, native="ContactDrive.SLDPRT", native_sha256="2"*64),
                    finger=dict(source, native="StepJaw.SLDPRT", native_sha256="3"*64),
                    structure="s.json", structure_sha256="b"*64, interference="i.json", interference_sha256="c"*64)
    data["contact"] = dict(product="case", assembly_no="Trial-C", readback=readback)
    return JawFit(**data)


def records(report):
    digests = {"trial.SLDASM": "a"*64, "ContactDrive.SLDPRT": "2"*64, "StepJaw.SLDPRT": "3"*64,
               "part.SLDPRT": "4"*64}
    root = dict(path=[], definition="trial.SLDASM|Main")
    rows, locations = [root], []
    for item in report["contact"]["assembly"]["components"]:
        place = item["place"]
        pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        row = dict(path=[item["id"]], definition=item["source"][5:]+"|Default")
        rows.append(row)
        locations.append(dict(row, matrix_mm=pose))
    pose = dict(ok=True, configuration="Main", suppressed=[], native=rows,
                locations=locations, native_sha256=digests)
    check = dict(ok=True, method="exact", file="trial.SLDASM", native_sha256=digests,
                 references=list(digests)[1:], count=0, interferences=[], unconfirmed_interferences=[])
    return dict(structure=pose, interference=check)


def fixture(drive, land=False):
    req = request(land)
    shapes = ribbed() if land else {"case": box()}
    result = design_jaws(req, drive, products=shapes)
    plan = result["contact"]["drive_copy"]
    assert [b["dy_mm"] for b in plan["bodies"]] == pytest.approx([.5, 0, -.5])
    actual = [_mounted(s, translate(0, y, 0)[:3]) for s, y in zip(drive, (.5, 0, -.5))]
    part = shapes["case"]
    return [req, result, drive, actual[::-1], _expected_finger(result["parameters"]), part, part, records(result)]


@pytest.mark.parametrize("land,area", [(False, 24.), (True, 15.2)])
def test_readback_uses_actual_assembled_fingers_and_reordered_bodies(drive, land, area):
    args = fixture(drive, land)
    result = args[1]
    verify_contact(*args)
    read = result["contact_readback"]
    assert read["matched"] and not result["motion_authorized"]
    assert [s["area_mm2"] for s in read["sides"]] == pytest.approx([area]*2)
    assert all(s["overlap_mm3"] == 0 for s in read["sides"])


def test_air_gap_is_not_contact_despite_zero_native_interferences(drive):
    args = fixture(drive)
    args[5] = box(y=-11.9, width=23.8)
    verify_contact(*args)
    assert set(args[1]["issues"]) == {"contact_patch", "contact_geometry"}
    assert "trial" not in args[1] and "contact" not in args[1]


def test_stale_drive_or_pose_rejected(drive):
    args = fixture(drive)
    with pytest.raises(ValueError, match="drive body"):
        verify_contact(*args[:3], drive, *args[4:])
    args[-1]["structure"]["locations"][-1]["matrix_mm"][1][3] += .001
    with pytest.raises(ValueError, match="placement"):
        verify_contact(*args)


def test_rotated_workpiece_keeps_its_registration_during_readback(drive):
    from cadmcp.ir.assembly_resolve import invert_rigid

    args = fixture(drive)
    req = args[0]
    pose = matmul(translate(-41, 0, 2), rotate_xyz(0, 0, -90))
    req.pickup.products["case"].drive_from_product_mm = tuple(map(tuple, pose))
    part = _mounted(args[5], invert_rigid(pose)[:3])
    args[1] = design_jaws(req, drive, products={"case": part})
    args[5] = args[6] = part
    args[-1] = records(args[1])
    assert args[-1]["structure"]["locations"][-1]["matrix_mm"] == pose
    verify_contact(*args)
    assert args[1]["contact_readback"]["matched"]


def test_same_bounds_with_different_housing_is_rejected(drive):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    args = fixture(drive)
    args[3][1] = BRepAlgoAPI_Cut(args[3][1], box(-2, 1, 0, 2, 2, 10)).Shape()
    verify_contact(*args)
    assert args[1]["issues"] == ["contact_geometry"]
    assert not args[1]["contact_readback"]["matched"]


def test_movement_is_bound_to_unique_bodies(drive):
    plan = fixture(drive)[1]["contact"]["drive_copy"]["bodies"]
    bodies = [dict(name=str(i), box_mm=b["box_mm"]) for i, b in enumerate(plan)]
    assert _body_moves(plan, bodies[::-1]) == {"0": .5, "1": 0., "2": -.5}
    bodies[2]["box_mm"] = bodies[0]["box_mm"]
    with pytest.raises(ValueError, match="ambiguous"):
        _body_moves(plan, bodies)


@pytest.mark.parametrize("update", [dict(product="another"), dict(assembly_no="Test-1")])
def test_contact_product_and_drawing_identity(update):
    data = request().model_dump()
    data["contact"].update(update)
    with pytest.raises(ValidationError):
        JawFit(**data)


@pytest.mark.parametrize("wrong", [False, True])
def test_stage_checks_fresh_exports_and_never_overwrites_a_copy(drive, monkeypatch, tmp_path, wrong):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from cadmcp.changeset import _sha256
    from cadmcp.errors import CadError
    from cadmcp.gateway import jaw_trial

    req, result, _, moved, finger, part, _, _ = fixture(drive)
    req.contact.readback = None
    work = tmp_path/"work"
    work.mkdir()
    for ref in (req.drive, req.pickup.products["case"].source):
        path = work/ref.native
        path.write_bytes(path.name.encode())
        ref.native_sha256 = _sha256(path)
    (work/"StepJaw.SLDPRT").write_bytes(b"finger")
    released = []
    def build(src, dest, plan):
        assert src.parent == dest.parent != work and not dest.exists()
        dest.write_bytes(b"moved")
        return {"sha256": _sha256(dest)}

    def measure(count, data, _capture):
        _capture.extend(drive if data == b"source" or wrong else moved)

    monkeypatch.setattr(jaw_trial, "parallel_jaws", lambda *_: result)
    monkeypatch.setattr(jaw_trial, "_measure", measure)
    monkeypatch.setattr(jaw_trial, "_read", lambda b: finger if b == b"StepJaw.SLDPRT" else part)
    monkeypatch.setattr(jaw_trial, "_source_path", lambda *_: None)
    monkeypatch.setattr(jaw_trial, "_bytes", lambda *_: b"source")
    session = SimpleNamespace(work=work, root=tmp_path, target_id="sw", log=lambda *_: None)
    adapter = SimpleNamespace(single_project=lambda: nullcontext(5), project_memory=lambda _: nullcontext(),
                              require_idle_readback=lambda _: None, release_project_references=released.append,
                              build_contact_drive=build, export_contact_step=lambda f, _, step: step.write_bytes(f.name.encode()),
                              read_component_source=lambda *_: SimpleNamespace(part_no=req.part_no, native_configuration="Main"))
    target = SimpleNamespace(lock=nullcontext(), adapter=adapter)
    service = SimpleNamespace(_session=lambda: session, _target=lambda _: target, policy=None,
                              drawing_pool=SimpleNamespace(require_document_headroom=lambda *a, **k: None))
    dest = work/"ContactDrive.SLDPRT"
    if wrong:
        with pytest.raises(CadError, match="drive body"):
            jaw_trial.prepare(service, req)
        assert not dest.exists()
    else:
        published = jaw_trial.prepare(service, req)
        assert _sha256(dest) == published["native_sha256"]
        with pytest.raises(CadError, match="exists"):
            jaw_trial.prepare(service, req)
        assert _sha256(dest) == published["native_sha256"]
    assert released == [5]
