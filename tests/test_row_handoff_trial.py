import json
from copy import deepcopy

import pytest

from cadmcp.changeset import _sha256
from cadmcp.handoff_trial import HandoffTrial, check_pose, plan_handoff
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.line_plan import ProcessLine
from test_module_board import _axis_plate, _handoff, _write, board
from test_process_line import call


def _pose(item):
    place = item["place"]
    return matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))


def _readback(root, asm):
    path = root/(asm["name"]+".SLDASM")
    path.write_bytes(b"trial assembly")
    snapshot = dict(ok=True, configuration="Main", suppressed=[], native_sha256={str(path): _sha256(path)},
                    native=[dict(path=[], definition=str(path)+"|Main")], locations=[])
    for v in asm["components"]:
        part = root/(v["source"].split(":")[1]+".SLDPRT")
        part.write_bytes(part.name.encode())
        snapshot["native_sha256"][str(part)] = _sha256(part)
        entry = dict(path=[v["id"]+"-native"], definition=str(part)+"|A")
        snapshot["native"].append(entry)
        snapshot["locations"].insert(0, dict(entry, matrix_mm=_pose(v)))
    record = root/"assembly.json"
    record.write_text(json.dumps(snapshot), encoding="utf8")
    return dict(configuration="Main", assembly_sha256=_sha256(path), structure=str(record),
                structure_sha256=_sha256(record))


def _stack_trial(request, root, *, transport=None, bank=None):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from cadmcp.learn.step_access import _cylinder
    from cadmcp.opposed_pilots import opposed_solid
    from cadmcp.row_rest import _reference

    req = _handoff(request, root)
    if transport:
        row = request["board"]["product_row"]
        row.pop("shared")
        req["payload_from_steps"]["products"].pop("cap")
        row["rest"]["transport"] = transport
    request["service"]["cases"][0]["return_ms"] = 1750
    req["ratings"]["payload"]["payload_kg"] = 1.3
    req["adapter"]["built"] = _axis_plate(root)
    if bank:
        request["board"]["receiver_bank"] = bank
        # The longer interval now admits the slower, lower-cost drive with
        # the same mounting pattern. Bind the sample to that trial.
        req["adapter"]["built"]["model"] = "cycle"
        req["ratings"]["cycle"]["speed_mm_s"] = 57
    first = call(request)
    b, layout = request["board"], first["board"]
    size = layout["length_mm"], layout["width_mm"]
    thick = b["thickness_mm"]
    body = BRepPrimAPI_MakeBox(gp_Pnt(-size[0]/2, -size[1]/2, 0), *size, thick).Solid()
    for x, y in layout["centers_mm"]:
        hole = _cylinder((x, y, 0), (0, 0, 1), layout["diameter_mm"]/2, -1, thick+1)
        body = BRepAlgoAPI_Cut(body, hole).Shape()
    b["built"] = _write(root/"board.step", body)
    riser = _write(root/"riser.step", opposed_solid(first["stack"]["length_mm"], **first["stack"]["profile"]))
    rest = _reference(ProcessLine(**request).board.product_row.rest, first["product_row"]["options"][0]["rest"])
    pad = _write(root/"rest.step", rest)
    raw = _readback(root, first["assembly"])
    b["stack"]["capture"] = dict(**raw, board_configuration="A", riser_configuration="A",
         board_native_sha256=_sha256(root/"ModuleBoard.SLDPRT"), riser_native_sha256=_sha256(root/"StationRiser.SLDPRT"),
         riser_step=riser["file"], riser_step_sha256=riser["sha256"],
         rest=dict(native_sha256=_sha256(root/"StationRest.SLDPRT"), step=pad["file"],
                   step_sha256=pad["sha256"], configuration="A"))
    return first


def test_readback_rejects_displaced_duplicate_or_changed_native_despite_zero_clashes(tmp_path):
    path = tmp_path/"Test.SLDASM"
    part = tmp_path/"Jaw.SLDPRT"
    sources = {"Pad": dict(file=part.name, configuration="A", native_sha256="b"*64)}
    asm = dict(name="Test", components=[
        dict(id=key, source="file:"+part.name, place=dict(offset=[x, 0, 0], rotate=[0, 0, 0]))
        for key, x in (("left", -4.5), ("right", 4.5))])
    snap = dict(ok=True, configuration="Main", native_sha256={str(path): "a"*64, str(part): "b"*64},
                native=[dict(path=[], definition=str(path)+"|Main")], locations=[], suppressed=[])
    for item in asm["components"]:
        row = dict(path=[item["id"]], definition=str(part)+"|A")
        snap["native"].append(row)
        snap["locations"].append(dict(row, matrix_mm=_pose(item)))
    clash = dict(ok=True, file=str(path), native_sha256=snap["native_sha256"], references=[str(part)],
                 method="exact", count=0, interferences=[], unconfirmed_interferences=[])
    assert check_pose(asm, sources, snap, clash, path)["matched"]
    for x in (-4.48, 4.5):
        drift = deepcopy(snap)
        drift["locations"][0]["matrix_mm"][0][3] = x
        assert not check_pose(asm, sources, drift, clash, path)["matched"]
    assert not check_pose(asm, sources, snap, dict(clash, unconfirmed_interferences=[{}]), path)["matched"]
    with pytest.raises(ValueError, match="inconsistent"):
        check_pose(asm, sources, snap, dict(clash, native_sha256={}), path)
    sources["Pad"]["native_sha256"] = "c"*64
    assert not check_pose(asm, sources, snap, clash, path)["matched"]


def test_reuse_is_a_native_workspace_filename_only():
    from cadmcp.handoff_trial import NativePart

    for name in ("../A.SLDPRT", "parts/A.SLDPRT", "B.SLDASM", "B.step"):
        with pytest.raises(ValueError):
            NativePart(file=name, sha256="a"*64)

def test_corrupt_manifest_or_reused_part_fails_before_cad(tmp_path, monkeypatch):
    from threading import RLock
    from types import SimpleNamespace
    from cadmcp.errors import CadError
    from cadmcp.gateway import handoff_trial as gateway

    work = tmp_path/"work"
    work.mkdir()
    part = work/"A.SLDPRT"
    part.write_bytes(b"new version")
    change = SimpleNamespace(root=tmp_path, work=work, target_id="sw")
    target = SimpleNamespace(lock=RLock(), adapter=SimpleNamespace(import_step_part=lambda *_: pytest.fail("import")))
    service = SimpleNamespace(_session=lambda: change, _target=lambda _: target, policy=None,
                              drawing_pool=SimpleNamespace(require_document_headroom=lambda *_: pytest.fail("CAD")))
    monkeypatch.setattr(gateway, "plan", lambda *_: dict(sources={"A": dict(file=part.name, reuse_sha256="a"*64)}))
    with pytest.raises(CadError, match="reuse mismatch"):
        gateway.prepare(service, None, None)
    assert list(tmp_path.iterdir()) == [work] and part.read_bytes() == b"new version"
    manifest = tmp_path/"handoff-witness.json"
    manifest.write_bytes(b"{}")
    with pytest.raises(CadError, match="digest changed"):
        gateway.verify(service, "open", "b"*64)


def test_external_trial_not_classified_as_standard_and_rollback_on_log_failure(tmp_path, monkeypatch):
    from threading import RLock
    from types import SimpleNamespace
    from cadmcp.gateway import handoff_trial as gateway

    work = tmp_path/"work"
    work.mkdir()
    step = tmp_path/"trial.step"
    step.write_bytes(b"solid")
    src = dict(step=str(step.resolve()), step_sha256=_sha256(step), file="Witness.SLDPRT",
               title="trial", part_no="T", reuse_sha256=None)
    monkeypatch.setattr(gateway, "plan", lambda *_: dict(sources={"Tool": dict(src)}))
    monkeypatch.setattr(gateway, "_read", lambda b: b)
    monkeypatch.setattr(gateway, "compare_import", lambda a, b: {"matched": a == b})

    def fail_log(*args):
        raise RuntimeError("journal")

    def imported(path, dest, props):
        assert "CADMCP_BOM_KIND" not in props
        assert props["DrawnBy"] == "AI" and props["CADMCP_SourceSHA256"] == _sha256(step)
        dest.write_bytes(path.read_bytes())

    info = SimpleNamespace(part_no="T", title="trial", material="AL6061", native_configuration="A")
    adapter = SimpleNamespace(import_step_part=imported, read_component_source=lambda *_: info,
                              export_contact_step=lambda f, _, back: back.write_bytes(f.read_bytes()))
    change = SimpleNamespace(root=tmp_path, work=work, target_id="sw", log=fail_log)
    target = SimpleNamespace(lock=RLock(), adapter=adapter)
    service = SimpleNamespace(_session=lambda: change, _target=lambda _: target,
                              policy=SimpleNamespace(check_read=lambda _: None),
                              drawing_pool=SimpleNamespace(require_document_headroom=lambda *a, **kw: None))
    trial = SimpleNamespace(trial_material="AL6061", station=1)
    manifest = tmp_path/"handoff-witness.json"
    with pytest.raises(RuntimeError, match="journal"):
        gateway.prepare(service, None, trial)
    assert not manifest.exists() and not list(work.iterdir())
    change.log = lambda *_: None
    prepared = gateway.prepare(service, None, trial)
    assert prepared["manifest_sha256"] == _sha256(manifest)
    assert prepared["sources"]["Tool"]["native_sha256"] == _sha256(work/src["file"])


def test_fixed_gap_is_not_a_swept_clearance_and_uses_measured_height():
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from cadmcp.handoff_trial import measure_pose_gaps

    positions = {"Finger1": (0, 0, 4), "Finger2": (5, 0, 4), "Load1_0": (0, 0, 0),
                 "Load2_0": (0, 0, 2), "Rest_1": (0, 0, -1)}
    spec = dict(components=[dict(id=k, source="file:box") for k in positions])
    trial = dict(poses=dict(crossing=spec, landing=spec), sources={"one": dict(file="box")},
                 active=1, occupancy=["A", "A"])
    snapshot = dict(locations=[dict(path=[k], matrix_mm=translate(*xyz)) for k, xyz in positions.items()])
    load = lambda _: BRepPrimAPI_MakeBox(1., 1., 1.).Solid()
    result = measure_pose_gaps(trial, "crossing", snapshot, {k: k for k in positions}, load)
    assert not result["swept"]
    first = result["primary_workpieces"]["Load1_0"]
    assert first["finger_distance_mm"] == pytest.approx([3., 5.])
    assert first["finger_low_minus_top_mm"] == pytest.approx([3., 3.])
    assert first["rest_distance_mm"] == pytest.approx(0.)
    assert result["primary_workpieces"]["Load2_0"]["finger_distance_mm"][0] == pytest.approx(1.)
    result = measure_pose_gaps(trial, "landing", snapshot, {k: k for k in positions}, load)
    assert list(result["primary_workpieces"]) == ["Load1_0"]


def test_closest_index_bounds_cover_endpoint_reverse_and_missed_midpoint(monkeypatch):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp import handoff_sweep as sweep

    def box(x, y):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, y, 0), .2, .2, .2).Solid()

    moving = {"finger": box(0, 0)}
    fixed = {"far": box(0, 50), "near": box(7.3, 2)}
    for interval in [(-10., 10.), (10., -10.)]:
        r = sweep.closest_index(moving, fixed, interval, .5)
        assert r["status"] == "separated" and r["against"] == "near"
        assert r["lower_bound_mm"] <= 1.8 <= r["distance_mm"]+1e-8
        assert r["distance_mm"]-r["lower_bound_mm"] <= .05
        assert r["offset_mm"] == pytest.approx(interval[0]+r["fraction"]*(interval[1]-interval[0]))
    edge = sweep.closest_index(moving, {"end": box(10.7, 0)}, (-10, 10), .2)
    assert edge["status"] == "separated" and edge["lower_bound_mm"] <= .5 <= edge["distance_mm"]
    thin = sweep.closest_index(moving, {"pin": box(3.41, 0)}, (-10, 10), .01)
    assert thin["status"] == "gap_review" and 3.19 < thin["offset_mm"] < 3.63
    assert sweep.closest_index(moving, fixed, (-10, 10), .5, budget=1)["status"] == "unresolved"

    def failed(*args):
        raise ValueError("no result")

    monkeypatch.setattr(sweep, "_separation", failed)
    assert sweep.closest_index(moving, fixed, (-10, 10), .5)["status"] == "unresolved"


def test_relative_paths_catch_opposing_jaws_and_clear_endpoints():
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.handoff_pick import _advance

    def block(x, y=0):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, y, 0), 1., 1., 1.).Solid()

    together = _advance(dict(left=block(0), right=block(8)), 0, dict(left=6., right=-6.), [], .1)
    assert together["issues"][0]["relative_travel_mm"] == 12.
    assert together["issues"][0]["status"] in ("contact", "blocked")
    result = _advance(dict(tray=block(0, -10), pin=block(0, 1)), 1, dict(tray=20.), [], .1)
    assert result["issues"] and result["issues"][0]["pair"] == ["tray", "pin"]
