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


def test_integrated_handoff_uses_real_stack_capture_and_yaw(board, tmp_path):
    from cadmcp.gateway import server

    first = _stack_trial(board, tmp_path/"ws")
    trial = HandoffTrial(basis="simulated", assembly_no="H", station=1, occupancy=["A", "B", "A", "B"],
                         trial_material="AL6061")
    req = ProcessLine(**board)
    with pytest.raises(ValueError, match="verified stack"):
        plan_handoff(req, trial, first)
    plan = server.cad_plan_handoff_assembly(req, trial)
    assert plan.get("ok"), plan
    assert not plan["motion_verified"] and not plan["production_release"]
    poses = {k: {i["id"]: i["place"] for i in asm["components"]} for k, asm in plan["poses"].items()}
    pitch, transfer = first["board"]["pitch_mm"], board["board"]["drive"]["transfer"]
    drop = transfer["lift"]["drop_mm"]
    jaw_x = transfer["jaws"]["negative"]["transform"][9]*1000
    cover_z = board["board"]["product_row"]["shared"][0]["transform"][11]*1000
    stroke = first["drive"]["traverse"]["transfer"]["grips"]["A"]["stroke_mm"][0]
    near_x, mid_x = -1.5*pitch, -.5*pitch
    assert plan["next_station"] == 3 and plan["crossing_x_mm"] == pytest.approx(mid_x)
    assert poses["landing"]["Load1_0"]["rotate"] == [0, 0, 90]
    assert poses["landing"]["Load1_0"]["offset"] == pytest.approx([near_x, 0, -drop])
    assert poses["raised"]["Load1_0"]["offset"][2] == 0
    assert poses["raised"]["Load1_1"]["offset"][2] == pytest.approx(cover_z)
    assert poses["landing"]["Finger1"]["offset"][0] == pytest.approx(near_x+jaw_x+stroke)
    assert poses["open"]["Finger1"]["offset"][0] == pytest.approx(near_x+jaw_x)
    assert poses["crossing"]["Finger1"]["offset"][0] == pytest.approx(mid_x+jaw_x)
    assert poses["crossing"]["Load1_0"] == poses["landing"]["Load1_0"]
    assert poses["raised"]["Load2_0"] == poses["landing"]["Load2_0"]
    assert poses["crossing"]["Rest_1"] == poses["landing"]["Rest_1"]
    assert plan["assembly_drawing"]["title_block"]["designer"] == "AI"
    assert "index_sweep" not in plan
    trial.trace_index = True
    traced = server.cad_plan_handoff_assembly(req, trial)
    assert traced.get("ok"), traced
    sweep = traced["index_sweep"]
    assert sweep["status"] == "separated" and sweep["interval_mm"] == pytest.approx([-pitch, pitch])
    assert sweep["pair_count"] == 5*(len(poses["crossing"])-5)
    assert traced["index_drawing"]["model"] == "IndexNear"
    assert traced["index_drawing"]["title_block"]["designer"] == "AI"
    near = traced["poses"]["nearest"]
    assert traced["poses"]["crossing"] == plan["poses"]["crossing"]
    for item in near["components"]:
        key = item["id"]
        x, y, z = poses["crossing"][key]["offset"]
        if key in ("Tool", "Adapter", "Carriage", "Finger1", "Finger2"):
            x += sweep["offset_mm"]
        assert item["place"]["offset"] == pytest.approx((x, y, z))
    from pathlib import Path
    from cadmcp.handoff_sweep import check_index_witness
    from cadmcp.learn.step_pair import _read

    def load(source):
        return _read(Path(source["step"]).read_bytes())

    snapshot = dict(locations=[dict(path=[v["id"]], matrix_mm=_pose(v)) for v in near["components"]])
    names = {k: k for k in poses["crossing"]}
    assert check_index_witness(traced, snapshot, names, load)["matched"]
    loc = next(v for v in snapshot["locations"] if v["path"] == [sweep["moving"]])
    loc["matrix_mm"][2][3] += 50
    assert not check_index_witness(traced, snapshot, names, load)["matched"]
    trial.occupancy.pop()
    assert "error" in server.cad_plan_handoff_assembly(req, trial)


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


def test_pick_receiver_replays_shared_load_and_rejects_missing_contacts(board, tmp_path):
    from pathlib import Path

    from cadmcp.gateway import server
    from cadmcp.handoff_pick import evaluate_pick
    from cadmcp.learn.step_pair import _read

    first = _stack_trial(board, tmp_path/"ws")
    trial = HandoffTrial(basis="simulated", assembly_no="H", station=1, occupancy=["A", "B", "A", "B"],
                         trial_material="AL6061",
                         pick=dict(basis="trial", undertravel_mm=2.6, park_offsets_y_mm=[1.5, 520.],
                                   compact_step_mm=4., serial_allowance_ms=640))
    req = ProcessLine(**board)
    plan = server.cad_plan_handoff_assembly(req, trial)
    assert plan.get("ok"), plan
    r = plan["pick_sweep"]
    assert r["status"] == "screened", r
    assert r["candidates"][0]["issues"] == ["insufficient_exit"]
    selected = r["candidates"][r["selected"]]
    assert selected["shortened"] and 0 < selected["park_offset_y_mm"] < 520
    assert selected["minimum_mean_y_speed_mm_s"] == selected["total_y_travel_mm"]*1.5625
    assert selected["minimum_y_accel_mm_s2"] == selected["park_offset_y_mm"]*39.0625
    assert not r["timing_verified"]
    from cadmcp.handoff_pick import same_pick_route
    assert same_pick_route(r, deepcopy(r))
    wrong = deepcopy(r)
    wrong["candidates"][r["selected"]]["park_offset_y_mm"] *= -1
    assert not same_pick_route(r, wrong)
    assert not r["actuation_verified"] and not r["retention_verified"] and not plan["production_release"]
    assert r["contacts"]["lower"]["patches"] == r["contacts"]["upper"]["patches"] == 3
    assert plan["pick_drawing"]["title_block"]["designer"] == "AI"
    phases = selected["stages"]
    assert list(phases) == ["descend", "close", "lift", "insert", "support", "release", "withdraw"]
    drop = board["board"]["drive"]["transfer"]["lift"]["drop_mm"]
    assert phases["lift"]["travels_mm"] == dict.fromkeys(("Finger1", "Finger2", "Load1_0", "Load1_1"), drop)
    assert set(phases["withdraw"]["travels_mm"]) == {"Load1_0", "Load1_1", "Receiver"}
    left, right = first["drive"]["traverse"]["transfer"]["grips"]["A"]["stroke_mm"]
    assert phases["release"]["travels_mm"] == pytest.approx({"Finger1": -left, "Finger2": right})

    def load(source):
        return _read(Path(source["step"]).read_bytes())

    frames = {v["id"]: _pose(v) for v in plan["poses"]["released"]["components"]}
    assert evaluate_pick(plan, load, frames)["selected"] == r["selected"]
    for role, axis in (("Rest_1", 2), ("Receiver", 2), ("Finger1", 0)):
        wrong = deepcopy(frames)
        wrong[role][axis][3] += .01
        failed = evaluate_pick(plan, load, wrong)
        assert failed["status"] == "unresolved" and failed["reason"] in ("support_plane", "jaw_plane")
    trial.pick.undertravel_mm = .01
    failed = server.cad_plan_handoff_assembly(req, trial)
    assert failed["pick_sweep"]["reason"] == "insufficient_approach_clearance"
    assert "released" not in failed["poses"] and "pick_drawing" not in failed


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


def test_transport_uses_rotated_step_centers_and_respects_original_budget(board, tmp_path):
    from cadmcp.gateway import server
    from cadmcp.handoff_pick import evaluate_pick, release_frames, same_pick_route
    from cadmcp.learn.step_pair import _read
    from pathlib import Path

    transport = dict(basis="uniform", acceleration_mm_s2=840, stop_acceleration_mm_s2=1050,
                     center_error_mm=.35, factor=1.4, friction_min=.45)
    first = _stack_trial(board, tmp_path/"ws", transport=transport)
    rest = first["product_row"]["options"][0]["rest"]
    checks = rest["transport"]["candidate"]["checks"]
    assert rest["rotation_deg"] == 90 and set(checks) == {"A", "B"}
    assert not any(v["issues"] for v in checks.values())
    # The whole declared unload allocation is credited once.
    credit = board["board"]["drive"]["transfer"]["lift"]["other_unload_ms"]
    cycle = dict(**transport, usable_stroke_mm=560, end_allowance_mm=7, speed_mm_s=4200,
                 allow_loaded_derating=True, settle_ms=25, support_ms=95, handover_reset_ms=230,
                 included_unload_ms=credit)
    trial = HandoffTrial(basis="simulated", assembly_no="H", station=1, occupancy=["A","B","A","B"],
                         trial_material="AL6061", pick=dict(basis="test", park_offsets_y_mm=[-330, 330],
                                                           undertravel_mm=2.6, compact_step_mm=4, cycle=cycle))
    row = board["board"]["product_row"]
    row["rest"]["pressure"] = dict(pad_material="AL6061", basis="test", normal_factor=1.7,
        products={v["name"]: dict(sha256=v["sha256"], basis="test", mean_limit_mpa=1.2, usable_area_fraction=.75)
                  for v in row["variants"]})
    req = ProcessLine(**board)
    blocked = server.cad_plan_handoff_assembly(req, trial)
    assert "withdrawn" not in blocked["poses"] and "exit_drawing" not in blocked
    assert any("receiver_handler" in v["issues"] for v in blocked["pick_sweep"]["candidates"])
    parallel = HandoffTrial(**dict(trial.model_dump(), parallel=dict(
        basis="separate handling", resources="independent", max_cells=4, gap_mm=55, pitch_step_mm=20,
        reserve_ms=180, envelope_mm=[3700, 1750, 950])))
    bank = server.cad_plan_handoff_assembly(req, parallel)
    study = bank["parallel_cells"]
    assert study["status"] == "screened", study["issues"]
    assert study["cells"] >= 2 and study["cell_period_ms"] == study["cells"]*study["input_pitch_ms"]
    assert len(study["stations"]) == len(trial.occupancy)
    assert all(row["index"]["status"] == "separated" and row["cell_cycle"]["slack_ms"] >= 0
               for row in study["stations"])
    assert not study["timing_verified"] and not bank["production_release"]
    assert set(bank["poses"]) == {"parallel"} and bank["parallel_drawing"]["title_block"]["designer"] == "AI"
    assert len(bank["poses"]["parallel"]["components"]) == study["cells"]*len(bank["witness"]["poses"]["withdrawn"]["components"])
    parallel.parallel.witness_position = "withdraw_stop"
    parallel.pick.cycle = type(trial.pick.cycle)(**cycle, stop=dict(
        basis="synthetic stop", delay_ms=15, forward_acceleration_mm_s2=0, min_deceleration_mm_s2=960))
    stop_bank = server.cad_plan_handoff_assembly(req, parallel)
    assert stop_bank["parallel_cells"]["status"] == "screened"
    def positions(b):
        return {item["id"]:item["place"]["offset"][1] for item in b["poses"]["parallel"]["components"]}
    stop_positions, nominal = positions(stop_bank), positions(bank)
    for i in range(study["cells"]):
        for key in ("Receiver", "Load1_0"):
            name = f"Cell{i+1}_{key}"
            shift = stop_positions[name]-nominal[name]
            assert shift == pytest.approx(.756 if study["options"][study["selected"]]["park_offset_y_mm"] > 0 else -.756)
    path = stop_bank["witness"]["pick_sweep"]
    stages = path["candidates"][path["selected"]]["stages"]
    assert stages["insert_stop"]["travels_mm"]["Receiver"] == pytest.approx(-shift)
    assert stages["withdraw_stop"]["travels_mm"]["Receiver"] == pytest.approx(shift)
    assert "制停" in stop_bank["poses"]["parallel"]["title"]
    parallel.parallel.resources = "shared"
    shared = server.cad_plan_handoff_assembly(req, parallel)
    assert shared["parallel_cells"]["issues"] == ["resource_schedule_required"] and not shared["poses"]
    trial.pick.cycle.included_unload_ms = credit+1
    with pytest.raises(ValueError, match="credit"):
        plan_handoff(req, trial, call(board))
    trial.pick.cycle.included_unload_ms = credit
    # Isolate scheduling in the same verified geometry with a larger time window.
    report = call(board)
    report["service"]["pitch_limit_ms"] = 11000
    plan = plan_handoff(req, trial, report)

    def load(item):
        return _read(Path(item["step"]).read_bytes())

    from cadmcp.handoff_pick import pick_witness
    pick_witness(plan, load)
    assert plan["exit_drawing"]["model"] == "PickExit"
    assert plan["exit_drawing"]["title_block"]["designer"] == "AI"
    frames = {v["id"]: _pose(v) for v in plan["poses"]["withdrawn"]["components"]}
    replay = evaluate_pick(plan, load, release_frames(plan, frames))
    assert same_pick_route(plan["pick_sweep"], replay)
    assert replay["stability"]["tip_limit_mm_s2"] == pytest.approx(checks["A"]["tip_limit_mm_s2"])
    assert not replay["retention_verified"] and not replay["timing_verified"]
    pressure = replay["pressure"]
    assert set(pressure["lower"]["pads"][0]["cases"]) == {"gravity"}
    assert set(pressure["upper"]["pads"][0]["cases"]) == {"gravity", "loaded", "stop"}
    predicted = report["product_row"]["options"][0]["rest"]["transport"]["candidate"]["checks"]["A"]["pressure"]
    assert pressure["upper"]["peak_mean_upper_mpa"] == pytest.approx(predicted["peak_mean_upper_mpa"])
    wrong = deepcopy(replay)
    wrong["pressure"]["upper"]["peak_mean_upper_mpa"] *= 2
    assert not same_pick_route(plan["pick_sweep"], wrong)
    del wrong["pressure"]
    assert not same_pick_route(plan["pick_sweep"], wrong)
    rejected = deepcopy(board)
    pressure = rejected["board"]["product_row"]["rest"]["pressure"]
    pressure["products"]["A"]["mean_limit_mpa"] = .00001
    current = rejected["board"]["product_row"]["rest"]["pad_diameter_mm"]
    pressure["alternative_diameters_mm"] = [3.5, 3.5, current, 6]
    low = call(rejected)
    failed_rest = low["product_row"]["options"][0]["rest"]
    assert "pad_mean_pressure" in failed_rest["issues"]
    assert len(failed_rest["diameter_search"]["options"]) == 3
    assert not failed_rest["diameter_search"]["eligible_mm"] and not low["jobs"]
    assert not failed_rest["diameter_search"]["applied"]
    board["board"]["product_row"]["rest"]["transport"]["stop_acceleration_mm_s2"] = 99999
    failed = call(board)
    assert "receiver_support" in failed["product_row"]["options"][0]["rest"]["issues"]
    assert not failed["jobs"]


def test_receiver_bank_nominal_pitch_retained_and_cable_reserves_space(board, tmp_path):
    from cadmcp.gateway import server

    root = tmp_path/"ws"
    bank = dict(basis="separate", resources="independent", cells=2, reserve_ms=180,
                receiver_budget_ms=3200, width_mm=12, gap_mm=1.3, gap_loss_mm=.7)
    transport = dict(basis="uniform", acceleration_mm_s2=840, stop_acceleration_mm_s2=1050,
                     center_error_mm=.35, factor=1.4, friction_min=.45)
    first = _stack_trial(board, root, transport=transport, bank=bank)
    layout = first["board"]
    assert layout["receiver_bank"]["original_pitch_mm"] == layout["pitch_mm"]
    assert layout["receiver_bank"]["axis_count"] == 8
    assert first["drive"]["cell_budget"]["index_limit_ms"] == 2*first["service"]["pitch_limit_ms"]-3380
    document = root/"sample.pdf"
    document.write_bytes(b"%PDF-test")
    profile = dict(basis="trial point", min_speed_mm_s=8, speed_mm_s=1100, acceleration_mm_s2=1400, payload_kg=3.5)
    catalog = dict(source="trial", document=str(document), document_sha256=_sha256(document),
        stroke_mm=560, width_mm=11, height_mm=61, carriage_top_mm=53, length_mm=690, nose_mm=45, cable_mm=120,
        motor_side="+y", below_mm=38, additional_upper_kg=.9,
        receiver=dict(basis="test", sha256=_sha256(root/"rest.step"), material="AL6061",
                      density_upper_kg_m3=2780, volume_allowance_percent=1.5),
        ratings=dict(fast=profile, slow=dict(profile, speed_mm_s=130), light=dict(profile, payload_kg=.7)))
    cycle = dict(**transport, usable_stroke_mm=560, end_allowance_mm=7, speed_mm_s=750,
        allow_loaded_derating=True, settle_ms=25, support_ms=95, handover_reset_ms=230,
        included_unload_ms=board["board"]["drive"]["transfer"]["lift"]["other_unload_ms"],
        stop=dict(basis="test", delay_ms=15, forward_acceleration_mm_s2=0, min_deceleration_mm_s2=960))
    trial = HandoffTrial(basis="trial", assembly_no="H", station=1, occupancy=["A","B","A","B"],
        trial_material="AL6061", pick=dict(basis="test", park_offsets_y_mm=[-330,330],
            undertravel_mm=2.6, compact_step_mm=4, cycle=cycle),
        parallel=dict(basis="separate", resources="independent", max_cells=4, reserve_ms=180,
            gap_mm=55, pitch_step_mm=20, envelope_mm=[3600,1150,900], catalog=catalog))
    def plan():
        return server.cad_plan_handoff_assembly(ProcessLine(**board), trial)
    result = plan()
    assert "parallel_cells" in result, result
    study = result["parallel_cells"]
    assert study["status"] == "screened", study["options"]
    selected = study["options"][study["selected"]]
    evidence = selected["receiver_bank"]
    assert evidence["direct_mount"]["height_margin_mm"] < 0
    assert evidence["eligible"] == ["fast"] and evidence["external_upper_kg"] > .9
    assert evidence["candidates"]["slow"]["retiming"]["requires_replan"]
    assert "payload" in evidence["candidates"]["light"]["issues"]
    assert selected["required_xyz_mm"][1] >= 810 and study["cells"] == 2
    assert study["slack_ms"] == 2*study["input_pitch_ms"]-180-selected["required_ms"]
    trial.parallel.catalog.cable_mm = 1700
    narrow = plan()
    assert not narrow["poses"] and "envelope_y" in narrow["parallel_cells"]["options"][0]["issues"]
    trial.parallel.catalog.receiver.sha256 = "0"*64
    assert "error" in plan()
    trial.parallel.catalog.receiver.sha256 = _sha256(root/"rest.step")
    document.write_bytes(b"%PDF-other")
    assert "source digest changed" in str(plan())
