import asyncio
import math

import pytest

from cadmcp.feed_buffer import BufferStudy
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.line_plan import ProcessLine
from test_feed_buffer_sizing import tolerance_trial
from test_module_board import _write
from test_process_line import example
import retired_entries as retired


def setup_rack():
    def option(t, d, price, risk=1):
        return dict(basis="trial", thickness_mm=t, recess_mm=d, risk=risk,
                    total_cost_minor=price, manufacturing=1, installation=1)

    return dict(basis="trial", part_no="P1", assembly_no="A1", material="HDPE", surface_treatment="无",
                stations=["2/9/1", "1/9/1"], grid_mm=1, diameter_tol_mm=.3, position_error_mm=.35,
                depth_tol_mm=.3, thickness_tol_mm=.5, outline_tol_mm=.5, handling_error_mm=.5,
                sliding_clearance_mm=.5, max_play_mm=3, grip_overhang_mm=10, lift_mm=16,
                min_lip_mm=10, min_floor_mm=10, min_web_mm=5, min_edge_mm=5, length_limit_mm=300,
                width_limit_mm=200, overhead_mm=180, bench_limit_g=5000, plate_allowance_g=10,
                blanks=dict(thin=option(22, 12, 10), shallow=option(22, 9, 20), deep=option(30, 16, 10),
                            normal=option(25, 12, 100), cheap=option(25, 12, 50, 2)))


def _case(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    request = example(tmp_path, monkeypatch)
    _, study, _ = tolerance_trial()
    root = tmp_path / "ws"
    for i, item in enumerate(study["products"].values()):
        item.update(_write(root / f"box{i}.step", BRepPrimAPI_MakeBox(8.-i, 10., 4.).Solid()))
    study["max_outer_mm"] = 55
    base = retired.cad_plan_feed_buffer(ProcessLine(**request), BufferStudy(**study))
    assert base["status"] == "trial", base
    cup = base["proposals"][base["selected"]]
    blank = BRepPrimAPI_MakeCylinder(cup["outside_mm"]/2, cup["height_mm"]).Solid()
    axis = gp_Ax2(gp_Pnt(0, 0, cup["height_mm"]-cup["depth_mm"]), gp_Dir(0, 0, 1))
    bore = BRepPrimAPI_MakeCylinder(axis, cup["bore_mm"]/2, cup["depth_mm"]+1).Solid()
    study["built"] = dict(code=base["selected"], **_write(root / "cup.step", BRepAlgoAPI_Cut(blank, bore).Shape()))
    return request, study, setup_rack()


def call(request, study, rack):
    args = dict(request=request, study=study, rack=rack)
    return asyncio.run(server.mcp.call_tool("cad_plan_buffer_rack", args)).structured_content


def test_pairing_from_registered_cup_to_native_seat_dimensions(tmp_path, monkeypatch):
    args = _case(tmp_path, monkeypatch)
    result = call(*args)
    assert result["selected"] == "normal" and not result["production_release"]
    assert result["cup_sha256"] == args[1]["built"]["sha256"]
    rows = result["proposals"]
    assert rows["thin"]["issues"] == ["floor"]
    assert rows["shallow"]["issues"] == ["lip"]
    assert rows["deep"]["issues"] == ["lift"]
    assert rows["normal"]["recipes"]["A"]["products"] == ["lid", "box"]
    assert rows["normal"]["recipes"]["B"]["products"] == ["lid", "other"]
    assert rows["normal"]["recipes"]["B"]["loaded_g"] - rows["normal"]["recipes"]["A"]["loaded_g"] == pytest.approx(95)
    fp = result["footprint_mm"]
    assert fp["diameter"] == 53 and fp["play"] == 2.45 and fp["entry_gap"] == .7
    assert fp["pitch"] == 65 and fp["grip_gap"] == 1
    upper = (fp["max_length"]*fp["max_width"]*25.5-2*math.pi*(52.7/2)**2*11.7)*.00095+10
    assert rows["normal"]["plate_upper_g"] == pytest.approx(upper)
    base, cup = result["jobs"]
    assembly = AssemblySpec(**result["assembly"])
    assert [c.place.to for c in assembly.components[1:]] == ["Base.CS_Seat1", "Base.CS_Seat2"]
    assert cup["drawing"]["title_block"]["Quantity"] == "2"
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    part = resolve_part(PartSpec(**base["part"]))
    plan = plan_part_drawing(DrawingSpec(**base["drawing"]), part, frame_left_mm=25)
    ops = compile_drawing(plan, "BufferBase.SLDPRT")
    rims = [target["opening_rim"] for op in ops if op.op == "ordinate_dimensions" for target in op.args["targets"]]
    assert len(rims) == 3
    assert {tuple(r["center_mm"]) for r in rims} == {(-32.5, 0, 25), (32.5, 0, 25)}
    assert all(r["diameter_mm"] == 53 for r in rims)
    assert [op.args["opening_rim"] for op in ops if op.op == "leader_note"] == rims[:2]


def test_rack_rechecks_source_station_and_lift_envelope(tmp_path, monkeypatch):
    request, study, rack = _case(tmp_path, monkeypatch)
    for stations in (["1/9/1"], ["1/9/1", "1/9/1"], ["1/9/1", "unknown"]):
        assert "error" in call(request, study, dict(rack, stations=stations))
    assert "error" in call(request, study, dict(rack, assembly_no="P1"))
    assert "error" in call(request, dict(study, built=None), rack)
    result = call(request, study, dict(rack, max_play_mm=2.44, length_limit_mm=100,
                                      width_limit_mm=60, overhead_mm=50, bench_limit_g=10))
    assert not result["jobs"] and not result["selected"]
    assert set(result["proposals"]["normal"]["issues"]) >= {
        "play", "max_length", "max_width", "overhead", "bench:A", "bench:B"}
    rack["blanks"]["deep"]["recess_mm"] = 900
    impossible = call(request, study, rack)["proposals"]["deep"]
    assert "floor" in impossible["issues"] and impossible["plate_upper_g"] > 0
    rack["blanks"]["equal"] = rack["blanks"]["normal"].copy()
    assert not call(request, study, rack)["jobs"]
    study["built"]["sha256"] = "0"*64
    assert "error" in call(request, study, rack)


@pytest.fixture
def verified_rack(tmp_path, monkeypatch):
    import json

    request, study, rack = _case(tmp_path, monkeypatch)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.changeset import _sha256
    from cadmcp.ir.assembly_resolve import translate

    root = tmp_path / "ws"
    fp = call(request, study, rack)["footprint_mm"]
    length, width = fp["length"], fp["width"]
    body = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, 25).Solid()
    for x in [-32.5, 32.5]:
        axis = gp_Ax2(gp_Pnt(x, 0, 13), gp_Dir(0, 0, 1))
        body = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeCylinder(axis, 26.5, 15.).Solid()).Shape()
    plate = _write(root / "plate.step", body)
    native = []
    poses = []
    files = {}
    capture = rack["capture"] = dict(configuration="Default", structure=str(root / "poses.json"))
    for name, step in (("assembly", None), ("plate", plate), ("cup", study["built"])):
        path = root / (name + (".SLDPRT" if step else ".SLDASM"))
        path.write_text(name, encoding="utf-8")
        files[str(path)] = _sha256(path)
        row = dict(definition=str(path)+"|Default", path=[], name=name)
        if not step:
            native.append(row)
            capture["assembly_sha256"] = files[str(path)]
            continue
        capture[name] = dict(native=str(path), native_sha256=files[str(path)], configuration="Default",
                             step=step["file"], sha256=step["sha256"])
        for index, x in enumerate([0] if name == "plate" else [32.5, -32.5]):
            item = dict(row, path=[name+str(index)])
            native.append(item)
            poses.append(dict(item, matrix_mm=translate(x, 0, 13 if name == "cup" else 0)))

    def run():
        snapshot = dict(ok=True, configuration="Default", native_sha256=files,
                        native=native, locations=poses, suppressed=[])
        path = root / "poses.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        capture["structure_sha256"] = _sha256(path)
        return call(request, study, rack)

    replay = run()
    assert replay["capture_check"]["matched"], replay
    assert len(replay["capture_check"]["overlaps"]) == 3
    import copy

    move = rack["withdrawal"] = dict(
        basis="upright empty", assembly_no="Travel", exit_x_mm=120, workspace_mm=[-180, 180, -120, 120],
        obstacles={"post": dict(x_mm=0, y_mm=-80, radius_mm=8)}, lane_pitch_mm=10, lane_steps=10,
        gap_mm=2, pickup_error_mm=.5, tracking_mm=.1, lift_error_mm=.2,
        horizontal=dict(speed_mm_s=400, acceleration_mm_s2=800, settle_ms=100, available_mm=200),
        vertical=dict(speed_mm_s=60, acceleration_mm_s2=300, settle_ms=150, available_mm=30),
        moving_limit_ms=6000)
    lifted = run()
    assert lifted["status"] == "trial"
    plan = lifted["withdrawal"]
    assert plan["entry_gap_mm"] == .6 and plan["lip_gap_mm"] == 2.5
    left, right = (plan["routes"][s] for s in rack["stations"])
    assert left["direct"]["issues"] == ["leg1:station:1/9/1"]
    assert left["chosen"]["lane_mm"] == 70 and right["chosen"]["lane_mm"] == 0
    assert plan["stroke_mm"] == {"x": 152.5, "y": 70, "z": 16}
    pose = plan["pose"]
    assert pose["center_mm"] == [32.5, 70, 29] and pose["instance"] == "Cup1"
    assert pose["closest"]["gap_lower_mm"] == 7.6
    assert pose["native_assembly"]["components"][1]["place"]["mode"] == "offset_csys"
    assert pose["native_assembly"]["components"][1]["source"] == "file:cup.SLDPRT"
    assert [leg["axis"] for leg in left["chosen"]["legs"]] == ["z", "y", "x", "y"]
    for change, issue in [({"obstacles": {}}, "equivalent_routes"), ({"lift_error_mm": .71}, "lip_crossing"),
                          ({"tracking_mm": .21}, "centering"), ({"pickup_error_mm": None}, "centering"),
                          ({"moving_limit_ms": left["chosen"]["time_ms"]-1}, "no_route"),
                          ({"exit_x_mm": 100}, "not_beyond_end")]:
        rack["withdrawal"] = dict(move, **change)
        stopped = run()
        assert issue in stopped["withdrawal"]["issues"] and not stopped["jobs"]
        assert "pose" not in stopped["withdrawal"] and "assembly" not in stopped
    rack["withdrawal"] = move
    lifted_cap = rack["withdrawal_capture"] = copy.deepcopy(capture)
    assert "error" in run()
    assembly = root / "travel.SLDASM"
    assembly.write_bytes(b"travel")
    lifted_cap["assembly_sha256"] = _sha256(assembly)
    moving_native, moving_poses = copy.deepcopy(native), copy.deepcopy(poses)
    moving_native[0]["definition"] = str(assembly)+"|Default"
    moving_files = {str(assembly): _sha256(assembly), **{k: v for k, v in files.items() if k.endswith(".SLDPRT")}}
    location = root / "travel.json"
    lifted_cap["structure"] = str(location)

    def check_pose(z):
        moving_poses[-1]["matrix_mm"] = translate(32.5, 70, z)
        location.write_text(json.dumps(dict(ok=True, configuration="Default", native_sha256=moving_files,
                                             native=moving_native, locations=moving_poses, suppressed=[])), encoding="utf-8")
        lifted_cap["structure_sha256"] = _sha256(location)
        return run()

    verified = check_pose(29)
    assert verified["withdrawal"]["capture_check"]["matched"]
    assert "未核横移" not in str(verified["unresolved"])

    return rack, run, check_pose, poses, native, files, root


def test_capture_checks_each_occurrence_and_depth_even_with_same_outline(verified_rack):
    rack, run, check_pose, poses, native, _, _ = verified_rack
    invalid = check_pose(29.1)
    assert not invalid["jobs"] and "pose_mismatch" in invalid["withdrawal"]["issues"]
    del rack["withdrawal"], rack["withdrawal_capture"]
    rack["blanks"]["normal"]["recess_mm"] = 11
    wrong = run()
    assert not wrong["jobs"] and "plate_geometry" in wrong["capture_check"]["errors"]
    rack["blanks"]["normal"]["recess_mm"] = 12
    poses[-1]["matrix_mm"][2][3] += .2
    moved = run()
    assert not moved["jobs"] and "pose:2/9/1" in moved["capture_check"]["errors"]
    poses.pop()
    native.pop()
    assert "error" in run()


@pytest.fixture
def opened_rack(verified_rack):
    import copy
    import json

    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.changeset import _sha256
    from cadmcp.ir.assembly_resolve import translate

    rack, run, _, poses, native, files, root = verified_rack
    capture = rack["capture"]
    stock = dict(width_mm=12, thickness_mm=4, height_mm=19, basis="fixture", total_cost_minor=150,
                 risk=1, manufacturing=2, installation=2)
    options = dict(small=stock, cheaper=dict(stock, total_cost_minor=120, risk=2),
                   wide=dict(stock, width_mm=35), short=dict(stock, height_mm=13),
                   deep=dict(stock, height_mm=40), thin=dict(stock, thickness_mm=2))
    pair = rack["jaws"] = dict(
        basis="open approach", part_no="TrialPad", assembly_no="Entry", material="AL6061",
        surface_treatment="无", pitch_mm=6, bore_mm=2.2, fastener_radius_mm=1.7, below_mm=2,
        wall_mm=.6, above_mm=4, engagement_mm=12, face_error_mm=.2, open_limit_mm=59,
        side_stroke_mm=8.8, reserve_mm=.5, increment_mm=.5, options=options)
    result = run()
    chosen = result["jaws"]
    assert chosen["selected"] == "small", chosen
    assert not chosen["purchase_authorized"] and not chosen["production_release"]
    row = chosen["proposals"]["small"]
    assert row["opening_mm"] == 59 and row["entry_gap_mm"] == 2.3
    assert row["side_stroke_mm"] == 8.8
    assert row["geometry_error_budget"]["max_um"] == 200
    assert row["geometry_error_budget"]["limiting"] == ["side_stroke"]
    assert chosen["proposals"]["thin"]["geometry_error_budget"]["max_um"] is None
    assert chosen["loose_offset_mm"] == 2.8 and chosen["pickup_limit_mm"] == .6
    assert chosen["separate_centering_required"]
    for key, code in (("wide", "radial_limit"), ("short", "engagement"), ("deep", "approach_stroke"),
                      ("thin", "fastener")):
        assert code in chosen["proposals"][key]["issues"]
    for change in (dict(side_stroke_mm=8.799), dict(open_limit_mm=58.999),
                   dict(options=dict(a=stock, b=stock))):
        rack["jaws"] = dict(pair, **change)
        rejected = run()
        assert not rejected["jobs"] and "pose" not in rejected["jaws"]
        assert "pose" not in rejected["withdrawal"] and "assembly" not in rejected
    rack["jaws"] = pair
    pose = chosen["pose"]
    assert len(AssemblySpec(**pose["assembly"]).components) == 5
    assert pose["job"]["drawing"]["title_block"]["designer"] == "AI"
    assert pose["job"]["drawing"]["title_block"]["Quantity"] == "2"
    finger = root / "finger.SLDPRT"
    finger.write_bytes(b"pad")
    asm = root / "open.SLDASM"
    asm.write_bytes(b"open")
    cap = rack["jaw_capture"] = copy.deepcopy(capture)
    cap.update(assembly_sha256=_sha256(asm), structure=str(root / "open.json"))
    stock_files = {str(asm): _sha256(asm), str(finger): _sha256(finger),
                   **{k: v for k, v in files.items() if k.endswith(".SLDPRT")}}
    rows, places = copy.deepcopy(native), copy.deepcopy(poses)
    rows[0]["definition"] = str(asm)+"|Default"
    for i, center in enumerate(pose["origins_mm"]):
        assert center[:2] == [-32.5, (-1 if i == 0 else 1)*31.5]
        item = dict(definition=str(finger)+"|Default", path=["Finger"+str(i)], name="finger")
        rows.append(item)
        places.append(dict(item, matrix_mm=translate(*center)))

    def verify_open(pitch, shift=0):
        pad = BRepPrimAPI_MakeBox(gp_Pnt(-6, -2, 0), 12., 4., 19.).Solid()
        for sign in (-1, 1):
            ax = gp_Ax2(gp_Pnt(sign*pitch/2, 0, 0), gp_Dir(0, 0, 1))
            pad = BRepAlgoAPI_Cut(pad, BRepPrimAPI_MakeCylinder(ax, 1.1, 19.).Solid()).Shape()
        step = _write(root / "pad.step", pad)
        cap["finger"] = dict(native=str(finger), native_sha256=_sha256(finger), configuration="Default",
                             step=step["file"], sha256=step["sha256"])
        path = root / "open.json"
        places[-1]["matrix_mm"][1][3] = 31.5+shift
        path.write_text(json.dumps(dict(ok=True, configuration="Default", native_sha256=stock_files,
                                        native=rows, locations=places, suppressed=[])), encoding="utf-8")
        cap["structure_sha256"] = _sha256(path)
        return run()

    good = verify_open(6)
    assert good["jaws"]["capture_check"]["matched"]
    assert len(good["jaws"]["capture_check"]["overlaps"]) == 10
    return verified_rack, verify_open


def test_open_finger_trial_and_readback(opened_rack):
    (rack, run, *_), verify_open = opened_rack
    for failed, code in [(verify_open(5.9), "finger_geometry"), (verify_open(6, .1), "pose:Finger2")]:
        assert not failed["jobs"] and "pose" not in failed["jaws"]
        assert code in failed["jaws"]["capture_check"]["errors"]
    rack["jaw_capture"]["assembly_sha256"] = rack["withdrawal_capture"]["assembly_sha256"]
    assert "error" in run()
    del rack["jaw_capture"], rack["withdrawal_capture"]
    assert "error" in run()


@pytest.fixture
def centered_rack(opened_rack):
    import copy
    import json

    from cadmcp.changeset import _sha256
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate

    (rack, run, _, _, _, _, root), _ = opened_rack
    rack["centering"] = dict(assembly_no="Contact", basis="geometry", initial_gap_mm=.25,
                             running_gap_mm=.05, wander_mm=.05, x_bias_mm=.03, y_bias_mm=.12)
    result = run()
    assert result["centering"]["feasible_orders"] == ["xy"]
    pose = result["centering"]["pose"]
    assert pose["job"]["drawing"]["title_block"]["Quantity"] == "4"
    assert result["jaws"]["pose"]["job"]["drawing"]["title_block"]["Quantity"] == "2"
    assert len(AssemblySpec(**pose["assembly"]).components) == 7
    rack["centering"]["initial_gap_mm"] = 0
    refused = run()
    assert not refused["jobs"] and "assembly" not in refused
    assert all("pose" not in refused[k] for k in ("withdrawal", "jaws", "centering"))
    rack["centering"]["initial_gap_mm"] = .25
    cap = rack["centering_capture"] = copy.deepcopy(rack["jaw_capture"])
    assert "error" in run()
    frame = json.loads((root / "open.json").read_text(encoding="utf-8"))
    asm = root / "contact.SLDASM"
    asm.write_bytes(b"contact")
    cap.update(assembly_sha256=_sha256(asm), structure=str(root / "contact.json"))
    frame["native_sha256"].pop(str(root / "open.SLDASM"))
    frame["native_sha256"][str(asm)] = _sha256(asm)
    frame["native"][0]["definition"] = str(asm)+"|Default"
    pad = frame["native"][-1]
    del frame["native"][-2:], frame["locations"][-2:]
    for i, origin in enumerate(pose["origins_mm"]):
        item = dict(pad, path=[f"Finger{i+1}"])
        transform = matmul(translate(*origin), rotate_xyz(0, 0, 90 if i >= 2 else 0))
        frame["native"].append(item)
        frame["locations"].append(dict(item, matrix_mm=transform))

    def check():
        path = root / "contact.json"
        path.write_text(json.dumps(frame), encoding="utf-8")
        cap["structure_sha256"] = _sha256(path)
        return run()

    good = check()["centering"]["capture_check"]
    assert good["matched"] and len(good["overlaps"]) == 21
    assert len(good["contacts"]) == 4 and all(t["gap_mm"] <= 1e-6 for t in good["contacts"])
    return rack, check, frame, pose


def test_two_axis_contact_needs_correct_rotations_and_four_verified_fingers(centered_rack):
    from cadmcp.ir.assembly_resolve import translate

    _, check, frame, pose = centered_rack
    frame["locations"][-1]["matrix_mm"] = translate(*pose["origins_mm"][-1])
    bad = check()
    assert not bad["jobs"] and "pose:Finger4" in bad["centering"]["capture_check"]["errors"]


def test_grip_requires_measured_configuration_geometry_and_design_acceleration(centered_rack):
    from pathlib import Path

    from cadmcp.learn.step_pair import _volume_center
    from cadmcp.learn.step_scene import _StepSources
    from test_grip_drive import option, request

    rack, run, _, _ = centered_rack
    base = request(horizontal_accel_mm_s2=1000, vertical_accel_mm_s2=500, radial_cg_mm=1)
    opts = option(installed_opening_mm=59, finger_limit_kg=1)
    source = _StepSources()

    def reading(name, density):
        cap = rack["centering_capture"][name]
        solid = source[Path(cap["step"]).resolve(), cap["sha256"]]
        volume, center = _volume_center(solid)
        return dict(configuration="Default", configurations=["Default"], material="trial", database="fixture",
                    sha256=cap["native_sha256"], mass_kg=volume*density/1e9, volume_mm3=volume,
                    bodies=[dict(volume_mm3=volume, area_mm2=1)], override_mass=False,
                    center_mm=center, solid_center_mm=center[:], inertia_diagonal_kg_m2=[1, 1, 1])

    grip = rack["grip"] = dict(cup=reading("cup", 950), finger=reading("finger", 2700),
                               duty=base["duty"], candidates={"a": opts}, currency="CNY",
                               cg_height_error_mm=1, radius_loss_mm=.2, accessory_kg=.01)
    # At a 30 N static upper bound the extra normal reaction breaches the wall limit.
    assert run()["grip"]["proposals"]["a"]["issues"] == ["wall"]
    opts["closing"]["high_N"] = 29
    result = run()
    assert result.get("grip", {}).get("selected") == "a", result.get("error") or result.get("grip")
    assert result["grip"]["inputs"]["opening_mm"] == 59 and result["grip"]["empty_only"]
    assert result["grip"]["inputs"]["mass_upper_kg"] > grip["cup"]["mass_kg"]
    from cadmcp.changeset import _sha256
    from cadmcp.jaw_bridge import JawBridge, _reference_plate
    from test_grip_drive import bridge_fixture

    adapter = bridge_fixture(open_row_radius_mm=21, stroke_upper_mm=10, drive_pitch_mm=5,
                             drill_mm=2.2, seat_mm=4, seat_depth_mm=2.5, head_diameter_mm=4, head_height_mm=2.4,
                             pad_pitch_mm=6, pad_bore_mm=2.2, pad_setback_mm=2, pad_head_radius_mm=1.7,
                             thickness_mm=5, wall_mm=.5, radial_limit_mm=34.8, envelope_error_mm=.1)
    opts.update(installed_opening_mm=None, bridge=adapter, stroke_mm=20)
    probe = run()
    assert "grip" in probe, probe.get("error")
    row = probe["grip"]["proposals"]["a"]
    assert "trial_job" in row["bridge"], row
    cap = rack["centering_capture"]
    root = Path(cap["structure"]).parent
    part = root / "test_bridge.SLDPRT"
    part.write_bytes(b"extra bridge")
    shape = _reference_plate(JawBridge(**adapter), row["bridge"])
    step = _write(root / "bridge.step", shape)
    export = dict(native=str(part), native_sha256=_sha256(part), configuration="Default",
                  step=step["file"], sha256=step["sha256"])
    cap["test_bridge"] = export
    frame = reading("test_bridge", 2700)
    del cap["test_bridge"]
    grip["bridge_capture"] = dict(candidate="a", export=export, mass=frame)
    trial = run()
    assert "grip" in trial, trial.get("error")
    fit = trial["grip"]["proposals"]["a"]["bridge"]["capture_check"]
    assert fit["matched"] and fit["virtual_only"] and not fit["native_assembly_verified"]
    assert len(fit["pairs"]) == 34 and sum(p["intended_contact"] for p in fit["pairs"]) == 4
    assert not trial["jobs"] and not trial["grip"]["selected"]
    # The runtime check needs both verified mass frames and all four pad contacts.
    root_case = grip["bridge_capture"]["root"] = dict(
        basis="seated plate", normal_upper_N=30, position_error_mm=.2, bearing_arm_mm=2,
        accessory_arms_mm=[5, 15, 26])
    case = run()["grip"]["proposals"]["a"]
    assert "root_rating" in case["missing"]
    assert case["bridge"]["root_loads"]["status"] == "rating_required"
    root_case["rating"] = dict(basis="test box", forces_N=[20, 100, 100], moments_Nmm=[1, 1000, 1000])
    blocked = run()["grip"]["proposals"]["a"]
    assert blocked["bridge"]["root_loads"]["exceeded"] == ["Mx"]
    assert "root_rating" in blocked["issues"] and "trial_job" not in blocked["bridge"]
    del grip["bridge_capture"]["root"]
    for field, bad in [("drive_pitch_mm", 5.1), ("pad_pitch_mm", 6.1), ("face_error_mm", .201)]:
        prior = adapter[field]
        adapter[field] = bad
        assert "error" in run()
        adapter[field] = prior
    part.write_bytes(b"changed")
    assert "error" in run()
    del grip["bridge_capture"], opts["bridge"]
    opts.update(installed_opening_mm=59, stroke_mm=22)
    grip["duty"].update(wall_limit_N=None, wall_basis=None)
    held = run()
    assert not held["jobs"] and held["grip"]["missing"] == ["wall_limit"]
    assert "pose" not in held["centering"]
    for obj, key, wrong in [(grip["cup"], "sha256", "a"*64), (grip, "currency", "EUR"),
                            (grip["duty"], "horizontal_accel_mm_s2", 799),
                            (grip["duty"], "radial_cg_mm", 0), (grip, "radius_loss_mm", 100),
                            (grip["finger"], "mass_kg", .2)]:
        before = obj[key]
        obj[key] = wrong
        assert "error" in run()
        obj[key] = before
    for key in ("center_mm", "solid_center_mm"):
        grip["finger"][key][1] += .1
    assert "error" in run()
    del rack["centering_capture"]
    assert "error" in run()


def test_withdrawal_common_stroke_and_clearance_boundary():
    from fractions import Fraction

    from cadmcp.buffer_withdrawal import _choose, _separation

    routes = {lane: dict(chosen=None, alternatives=[dict(route=dict(lane_mm=lane, time_ms=8))])
              for lane in (50, -60)}
    assert _choose(routes, 109) == "shared_y_stroke"
    assert _choose(routes, 110) is None
    assert [r["chosen"]["lane_mm"] for r in routes.values()] == [50, -60]
    for direction in (-1, 1):
        for delta in (Fraction(-1, 1000), 0, Fraction(1, 1000)):
            y = direction*(7+delta)
            clear, lower, closest = _separation(2, 0, (10, y), (-10, y), 5, 2)
            assert clear == (delta >= 0)
            assert lower == 2+delta and closest == (2, y)


def test_rim_selection_preserves_datum_and_requires_correct_edge(monkeypatch):
    from unittest.mock import Mock

    from cadmcp.adapters.solidworks import hole_note_print
    from cadmcp.adapters.solidworks.executor import OpFailed

    ex, view = Mock(), Mock()
    ex._qi.side_effect = lambda item, kind: item
    ex._k.side_effect = lambda key, default: default
    manager = ex.model.SelectionManager
    rim = dict(center_mm=[0, 0, 12], axis=[0, 0, 1], diameter_mm=40)
    wrong = dict(rim, center_mm=[0, 0, 10])
    monkeypatch.setattr(hole_note_print, "_edge_circle", lambda ex, item: item)
    manager.GetSelectedObjectCount2.return_value = 1
    manager.GetSelectedObjectType3.return_value = 1
    manager.GetSelectedObject6.return_value = rim
    body = Mock()
    body.GetEdges.return_value = [wrong, rim]
    view.ReferencedDocument.GetBodies2.return_value = [body]

    def select(edge, append):
        assert edge == rim and append
        manager.GetSelectedObjectCount2.return_value += 1
        return True

    view.SelectEntity.side_effect = select
    hole_note_print.select_exit_rim(ex, view, "X1", rim, index=2)
    ex.model.ClearSelection2.assert_not_called()
    manager.GetSelectedObject6.assert_called_with(2, -1)
    manager.GetSelectedObject6.return_value = wrong
    with pytest.raises(OpFailed, match="preceding"):
        hole_note_print.select_exit_rim(ex, view, "X1", rim, index=2)
    with pytest.raises(OpFailed, match="could not select"):
        hole_note_print.select_exit_rim(ex, view, "X2", rim, index=3)
