import json
import math
import shutil
from pathlib import Path

import anyio
import pytest
from cylinder_station import ASSEMBLY, BASE_PLATE, MOUNT_PLATE
from test_sw_fake import _reference_com, _write_native_references, sw_svc  # noqa: F401  (fixture)

from cadmcp import calc
from cadmcp.adapters.base import BuildResult
from cadmcp.changeset import _sha256
from cadmcp.errors import SPEC_INVALID, CadError
from cadmcp.gateway import release_gates
from cadmcp.gateway.server import init
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.release import PublishedRevision


def test_cylinder_vertical():
    r = calc.cylinder({"load_kg": 20, "orientation": "vertical", "stroke_mm": 50})
    # F=196.2N, D=√(4F/(π·0.5·0.5))=31.6 → Φ32
    assert r["selection"]["bore"] == 32
    assert r["result"]["required_bore_mm"] == pytest.approx(31.6, abs=0.1)


def test_cylinder_pull_needs_bigger_bore():
    r = calc.cylinder({"force_N": 380, "direction": "pull", "load_rate": 0.7})
    # 推需 D≥37.2→40；拉需 D²-d²≥37.2²，40²-16²=1344<1384 → 50
    assert r["selection"]["bore"] == 50


def test_screw_drive_selects_servo():
    r = calc.screw_drive({"load_kg": 30, "stroke_mm": 400, "speed_mm_s": 500, "accel_time_s": 0.15})
    assert r["steps"][0]["value"] == 10  # 500/10*60=3000rpm
    assert r["selection"]["servo_W"] in (100, 200, 400)
    assert r["selection"]["inertia_ratio"] <= 10
    rv = calc.screw_drive({"load_kg": 30, "stroke_mm": 400, "speed_mm_s": 500, "orientation": "vertical"})
    assert rv["selection"]["brake"] and rv["result"]["T_rms_Nm"] > r["result"]["T_rms_Nm"]


def test_belt_and_bolt():
    r = calc.belt_drive({"load_kg": 5, "stroke_mm": 800, "speed_mm_s": 1500})
    assert r["selection"].get("servo_W")
    b = calc.bolt({"size": "M6", "count": 4, "grade": "12.9", "shear_N": 2000})
    assert b["result"]["pass"]
    b2 = calc.bolt({"size": "M4", "count": 2, "shear_N": 3000})
    assert not b2["result"]["pass"] and b2["warnings"]
    with pytest.raises(CadError):
        calc.run("gear", {})


@pytest.mark.parametrize("loads", [{}, {"shear_N": 0}, {"tension_N": 0}, {"tension_N": 0., "shear_N": 0}])
def test_bolt_needs_a_load_before_reporting_a_selection(loads):
    report = calc.run("bolt", {"size": "M8", "count": 2, **loads})
    assert report["result"]["pass"] is False
    assert report["warnings"] and not report["selection"]
    assert calc.verify_calculation(report, "bolt") == report
    report["result"]["pass"] = True
    with pytest.raises(ValueError):
        calc.verify_calculation(report, "bolt")


@pytest.mark.parametrize("patch", [
    {"size": "M8×1.0"}, {"size": "M8x1"}, {"pitch": 1}, {"pitch_mm": 1.25}, {"tension": 10},
    {"size": 8}, {"grade": True}, {"grade": "7.9"}, {"count": True}, {"count": "2"},
    {"count": 0}, {"count": -1}, {"count": 1.5}, {"count": 10**500}, {"count": float("nan")},
    {"tension_N": -20}, {"tension_N": True}, {"tension_N": "20"}, {"shear_N": None},
    {"shear_N": -1}, {"shear_N": float("inf")}, {"friction": 0}, {"friction": -1},
    {"friction": "0.15"}, {"preload_ratio": 0}, {"preload_ratio": 1}, {"preload_ratio": 2},
    {"preload_ratio": False}, {"safety_factor": .99}, {"safety_factor": float("nan")},
    {"shear_N": 1.7e308}, {"friction": 1e307}, {"friction": 5e-324, "preload_ratio": 5e-324},
    {"tension_N": 1e308, "safety_factor": 1e308}, {"tension_N": 5e-324},
])
def test_bolt_rejects_unrecognized_or_invalid_values(patch):
    with pytest.raises(CadError) as exc:
        calc.run("bolt", {"size": "M8", "count": 2, "shear_N": 100, **patch})
    assert exc.value.code == SPEC_INVALID


def test_bolt_bounds_combined_loads_and_accepts_whole_parameter_count():
    params = dict(size="m8", count=2.0, grade=8.8, tension_N=1200, shear_N=100)
    report = calc.run("bolt", params)
    assert report["result"] == {
        "preload_N": 16397., "tension_utilization": .128, "slip_utilization": .032, "pass": True,
    }
    assert report["selection"] == {"bolt": "2×M8 8.8级"}
    assert calc.verify_calculation(report, "bolt") == report
    tension = calc.bolt(dict(params, shear_N=0, safety_factor=1))
    assert tension["result"]["pass"] and "slip_utilization" not in tension["result"]
    shear = calc.bolt(dict(params, tension_N=0))
    assert shear["result"]["pass"] and "tension_utilization" not in shear["result"]


def test_pull_reduces_friction_and_high_preload_can_exhaust_tensile_reserve():
    args = dict(size="M5", count=1, shear_N=560)
    assert calc.bolt(args)["result"]["pass"]
    combined = calc.bolt(dict(args, tension_N=1000))
    assert combined["result"]["slip_utilization"] > 1 and not combined["result"]["pass"]
    assert not combined["selection"]
    opened = calc.bolt(dict(args, tension_N=4300))
    assert not opened["result"]["pass"] and "slip_utilization" not in opened["result"]
    high = calc.bolt(dict(size="M5", count=1, tension_N=1000, preload_ratio=.9))
    assert not high["result"]["pass"] and not high["selection"]


def test_bolt_missing_load_report_is_not_a_passing_calculation(svc):
    svc.change_begin("BoltCheck")
    params = {"size": "M8", "count": 1}
    with pytest.raises(CadError) as exc:
        svc.calc("bolt", dict(params, shear_N=100, pitch=1))
    assert exc.value.code == SPEC_INVALID
    report = svc.calc("bolt", params)
    path = Path(report["report"])
    saved = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    verified = calc.verify_calculation(saved, "bolt")
    assert verified["result"]["pass"] is False and verified["selection"] == {}
    assert verified["warnings"][0] in path.read_text(encoding="utf-8")


def test_calc_report_in_session(svc):
    svc.change_begin("C")
    r = svc.calc("cylinder", {"load_kg": 20, "orientation": "vertical", "stroke_mm": 50})
    assert r["library_matches"] == ["CYL-ISO32x50"]  # 示例件 CYL-SC* 不再推荐
    md = open(r["report"], encoding="utf-8").read()
    assert "计算书" in md and "D = √(4F" in md
    review = svc.prepare_review()
    evidence = json.loads(Path(review["evidence"]).read_text(encoding="utf-8"))
    assert review["verified_calculations"] == 1 and evidence["calculations"][0]["parameter_checks"] == []


def test_calc_matches_library_servo(svc):
    r = svc.calc("screw_drive", {"load_kg": 25, "stroke_mm": 300, "speed_mm_s": 400})
    assert r["selection"]["servo_W"] == 200 and r["selection"]["flange"] == 60
    # 库里的伺服电机都是示例数据，没有可推荐的已核对条目；检索仍能查到并标明示例
    assert r["library_matches"] == []
    assert [(i["code"], i["status"]) for i in svc.search_library("SRV-60-200W")["items"]] == [("SRV-60-200W", "example")]


def test_seat_fit_mcp_recalculation(svc):
    svc.change_begin("SeatVariants")
    server = init(svc)
    params = dict(channel_width_mm=45, root_radius_mm=18, end_distance_mm=26, shoulder_diameter_mm=48,
                  across_flats_mm=42, bore_diameter_mm=36, pilot_diameter_mm=34.6, offset_bound_mm=.9)

    async def compute():
        result = await server.call_tool("cad_calc", {"kind": "seat_fit", "params": params})
        return result.structured_content

    report = anyio.run(compute)
    gaps = report["result"]
    assert report["ok"] and gaps["geometry_only"] and gaps["limiting"] == "radial"
    # 槽根控制：r − hypot(x − (端距 − r), 半对边距 − (半槽宽 − r))，x = √(24² − 21²)
    assert gaps["profile_gap_mm"] == pytest.approx(18 - math.hypot(math.sqrt(24**2 - 21**2) - 8, 16.5), abs=1e-9)
    assert gaps["remaining_mm"] == pytest.approx(-.2)
    assert "无法保证" in report["warnings"][0]
    path = Path(report["report"])
    assert "导向孔径向余量" in path.read_text(encoding="utf8")
    assert svc.prepare_review(assemblies=[])["verified_calculations"] == 1
    saved = json.loads(path.with_suffix(".json").read_text(encoding="utf8"))
    saved["inputs"]["channel_width_mm"] = 46
    with pytest.raises(ValueError):
        calc.verify_calculation(saved, "seat_fit")
    with pytest.raises(CadError):
        calc.run("seat_fit", dict(params, root_radius_mm=23))


def test_installed_slots_mcp_recalculation(svc):
    svc.change_begin("SlotReview")
    server = init(svc)
    slot = dict(width_mm=9, center_distance_mm=14, rod_diameter_mm=8,
                axial_offset_mm=.073618254, transverse_offset_mm=0)
    params = {"slots": [slot] * 4}

    async def compute():
        result = await server.call_tool("cad_calc", {"kind": "slot_travel", "params": params})
        return result.structured_content

    report = anyio.run(compute)
    assert report["ok"] and report["result"]["geometry_only"]
    assert report["result"]["interval_mm"] == pytest.approx([-7.573618254, 7.426381746])
    path = Path(report["report"])
    assert "共同跨度" in path.read_text(encoding="utf8")
    assert svc.prepare_review(assemblies=[])["verified_calculations"] == 1
    saved = json.loads(path.with_suffix(".json").read_text(encoding="utf8"))
    saved["inputs"]["slots"][0]["width_mm"] = 8.5
    with pytest.raises(ValueError):
        calc.verify_calculation(saved, "slot_travel")


def test_slot_report_warnings_and_invalid_inputs():
    slot = dict(width_mm=9, center_distance_mm=14, rod_diameter_mm=8,
                axial_offset_mm=0, transverse_offset_mm=0)
    for offsets in ((-8, 8), (-7.5, 7.5), (8, 9)):
        report = calc.run("slot_travel", {"slots": [dict(slot, axial_offset_mm=x) for x in offsets]})
        assert report["warnings"] and not report["selection"]
    for invalid in ({}, {"slots": []}, {"slots": [dict(slot, width_mm=True)]}, {"slots": [slot], "bad": 1}):
        with pytest.raises(CadError):
            calc.run("slot_travel", invalid)


def test_review_calculation_follows_current_assembly_parameters(svc):
    svc.change_begin("CalculationReview")
    assembly = AssemblySpec.model_validate({**ASSEMBLY, "parameters": {"Travel": 50, "H": "200 + Travel"}})
    binding = {"stroke_mm": {"model": assembly.name, "parameter": "Travel"}}
    server = init(svc)

    async def size_actuator(stroke):
        result = await server.call_tool("cad_calc", {"kind": "cylinder", "params": {"force_N": 70, "stroke_mm": stroke},
                                                     "parameter_bindings": binding})
        assert result.structured_content["ok"], result
        return result.structured_content

    def review_rows():
        review = svc.prepare_review(assemblies=[])
        evidence = Path(review["evidence"])
        rows = json.loads(evidence.read_text(encoding="utf-8"))["calculations"]
        return review, evidence.parent, rows

    computed = anyio.run(size_actuator, 50)
    assert computed["parameter_bindings"] == binding
    _, _, before_build = review_rows()
    assert before_build[0]["parameter_checks"][0]["status"] == "unavailable"

    for spec in (BASE_PLATE, MOUNT_PLATE):
        svc.build(PartSpec.model_validate(spec))
    svc.build(assembly)
    svc.build(DrawingSpec(model=assembly.name))
    review, directory, (before,) = review_rows()
    assert review["verified_calculations"] == 1
    assert review["pending_calculations"] == []
    assert before["parameter_checks"] == [{"input": "stroke_mm", "model": assembly.name, "parameter": "Travel",
                                          "calculated": 50., "current": 50., "status": "matched"}]
    frozen = directory / before["evidence"]
    assert _sha256(frozen) == before["sha256"]
    assert "计算书" in (directory / before["file"]).read_text(encoding="utf-8")

    svc.set_project_parameters({assembly.name: {"Travel": 60}})
    _, _, (old,) = review_rows()
    assert old["parameter_checks"][0]["status"] == "changed"
    assert old["parameter_checks"][0]["current"] == 60.
    anyio.run(size_actuator, 60)
    review, _, (old, current) = review_rows()
    assert review["verified_calculations"] == 2
    assert review["pending_calculations"] == [old["name"]]
    assert [row["parameter_checks"][0]["status"] for row in (old, current)] == ["changed", "matched"]
    html = Path(review["report"]).read_text(encoding="utf-8")
    assert "选型计算" in html and "参数已变化" in html and "本版 60.0" in html

    source = Path(computed["report"]).with_suffix(".json")
    edited = json.loads(source.read_text(encoding="utf-8"))
    edited["selection"]["bore"] = 80
    source.write_text(json.dumps(edited), encoding="utf-8")
    review, directory, (invalid, current) = review_rows()
    assert review["verified_calculations"] == 1 and invalid["status"] == "failed"
    assert review["pending_calculations"] == [invalid["name"]]
    assert not (directory / before["evidence"]).exists()
    assert "计算书与当前公式复算结果不一致" in invalid["error"]["message"]
    assert _sha256(frozen) == before["sha256"]


@pytest.mark.usefixtures("signed_commits")  # 计算书随发布带出，真实目标上须工程师签署
def test_calculation_is_verified_and_restored_through_release_delivery(sw_svc, monkeypatch):
    service, adapter = sw_svc
    adapter.sw = _reference_com(lambda _: True)
    project = "CalculationDelivery"
    service.change_begin(project)
    regen = {"status": "ok", "errors": [], "warnings": []}
    spec = PartSpec.model_validate({"name": "StrokeBlock", "part_no": "CR01-001", "title": "行程试件", "material": "AL6061",
                                    "parameters": {"Travel": 50}, "base": {"type": "extrude", "thickness": 10,
                                    "profile": {"shape": "rect", "width": "Travel + 30", "height": 40}}})

    def build_part(spec, resolved, work):
        file = _write_native_references(work / f"{spec.name}.SLDPRT")
        with file.open("a", encoding="utf-8") as stream:
            stream.write(" " * int(resolved.parameters["Travel"]))
        return BuildResult(file, regen)

    def read_native(file, references):
        assert not references
        return {"kind": "part", "source": "cad", "file": str(file), "references": [],
                "bbox_mm": [80, 40, 10], "volume_mm3": 32000.}

    monkeypatch.setattr(adapter, "build_part", build_part)
    monkeypatch.setattr(adapter, "read_cold_native", read_native)
    part = service.build(spec)
    binding = {"stroke_mm": calc.CalculationParameterBinding(model=spec.name, parameter="Travel")}
    first = service.calc("cylinder", {"force_N": 70, "stroke_mm": 50}, parameter_bindings=binding)
    working = Path(part["file"]).parent
    markdown = Path(first["report"])
    relative_json = markdown.with_suffix(".json").relative_to(working).as_posix()
    expected = {file.relative_to(working).as_posix(): _sha256(file) for file in (markdown, markdown.with_suffix(".json"))}

    published = service.commit("A")
    assert published["published_calculation_files"] == expected
    release = Path(published["release"])
    manifest_file = release / "change_report.json"
    manifest_bytes = manifest_file.read_bytes()
    old_manifest = json.loads(manifest_bytes)
    assert old_manifest.pop("calculation_files") == expected
    manifest_file.write_text(json.dumps(old_manifest), encoding="utf-8")
    assert PublishedRevision.read(service.policy, project, "A").calculation_files == expected
    manifest_file.write_bytes(manifest_bytes)

    batch = service.pack_release(project, "A")
    assert batch["calculation_files"] == expected
    packed = Path(batch["directory"])
    incoming = shutil.copytree(packed, packed.with_name("incoming-calculations"))
    incoming_json = incoming / relative_json
    incoming_json.write_bytes(incoming_json.read_bytes() + b"\n")
    with pytest.raises(CadError, match="calculation file .* differs from its recorded SHA-256"):
        service.receive_delivery(str(incoming))
    incoming_json.write_bytes((release / relative_json).read_bytes())
    received = service.receive_delivery(str(incoming))
    restored = service.change_begin(project, base_delivery=received["directory"])
    assert {name: _sha256(Path(file)) for name, file in restored["restored_calculation_files"].items()} == expected
    # 交付包恢复的件按导入件对待，发布须工程师签署
    assert release_gates.imported(service, service._session(), adapter) == ["StrokeBlock.SLDPRT"]

    service.set_project_parameters({spec.name: {"Travel": 60}})
    latest = service.calc("cylinder", {"force_N": 70, "stroke_mm": 60}, parameter_bindings=binding)
    assert Path(latest["report"]).name == "02_cylinder.md"
    review = service.prepare_review(assemblies=[])
    rows = json.loads(Path(review["evidence"]).read_text(encoding="utf-8"))["calculations"]
    assert review["verified_calculations"] == 2 and review["pending_calculations"] == ["01_cylinder"]
    assert [row["parameter_checks"][0]["status"] for row in rows] == ["changed", "matched"]
    assert _sha256(release / relative_json) == expected[relative_json]


def test_rotated_seat_calculation_replays_and_detects_changed_angle(svc):
    svc.change_begin("RotatedSeat")
    params = dict(channel_width_mm=45, root_radius_mm=8, end_distance_mm=26, shoulder_diameter_mm=48,
                  across_flats_mm=42, bore_diameter_mm=36, pilot_diameter_mm=34.6, offset_bound_mm=.55,
                  rotation_bound_deg=6)
    report = svc.calc("seat_fit", params)
    assert report["result"]["swept_limiting"] == "side"
    # 半槽宽 22.5 − (21·cos6° + √(24² − 21²)·sin6°) − 偏心 0.55
    assert report["result"]["remaining_mm"] == pytest.approx(22.5 - 21*math.cos(math.radians(6)) - math.sqrt(135)*math.sin(math.radians(6)) - .55)
    assert "转角" in report["warnings"][0]
    assert svc.prepare_review(assemblies=[])["verified_calculations"] == 1
    saved = json.loads(Path(report["report"]).with_suffix(".json").read_text(encoding="utf8"))
    saved["inputs"]["rotation_bound_deg"] = 2
    with pytest.raises(ValueError):
        calc.verify_calculation(saved, "seat_fit")


def test_seat_pose_replay(svc):
    svc.change_begin("SeatPose")
    matrix = [[1,0,0,0], [0,1,0,0], [0,0,1,0], [0,0,0,1]]
    pose = dict(seat_transform_mm=matrix, bore_mouth_mm=[0,0,0], bore_axis=[0,0,1],
                wall_normal=[0,1,0], part_transform_mm=matrix, pilot_shoulder_mm=[0,.2,1],
                pilot_axis=[0,0,1], flat_normal=[0,-1,0])
    report = svc.calc("seat_fit", dict(channel_width_mm=45, root_radius_mm=8, end_distance_mm=26,
                                      shoulder_diameter_mm=48, across_flats_mm=42,
                                      bore_diameter_mm=36, pilot_diameter_mm=34.6, pose=pose))
    assert report["result"]["remaining_mm"] == pytest.approx(.5)
    assert "轴向" in report["warnings"][0]
    assert svc.prepare_review(assemblies=[])["verified_calculations"] == 1
    saved = json.loads(Path(report["report"]).with_suffix(".json").read_text(encoding="utf8"))
    saved["inputs"]["pose"]["pilot_shoulder_mm"][1] = .3
    with pytest.raises(ValueError):
        calc.verify_calculation(saved, "seat_fit")


def test_axial_seat_replay(svc):
    svc.change_begin("AxialSeat")
    inputs = dict(channel_width_mm=45, root_radius_mm=8, end_distance_mm=26,
                  shoulder_diameter_mm=48, across_flats_mm=42, bore_diameter_mm=36,
                  pilot_diameter_mm=34.6, channel_depth_mm=12, flat_length_mm=16,
                  bore_length_mm=7, pilot_length_mm=18, nut_span_mm=7)
    report = svc.calc("seat_fit", inputs)
    assert not report["warnings"]
    assert report["result"]["flat_reach_margin_mm"] == 4
    assert report["result"]["clamp_slack_mm"] == 0
    assert svc.prepare_review(assemblies=[])["verified_calculations"] == 1
    saved = json.loads(Path(report["report"]).with_suffix(".json").read_text(encoding="utf8"))
    saved["inputs"]["nut_span_mm"] = 7.15
    with pytest.raises(ValueError):
        calc.verify_calculation(saved, "seat_fit")
    trial = calc.run("seat_fit", dict(inputs, flat_length_mm=9.5, nut_span_mm=7.15))
    assert trial["result"]["remaining_mm"] == pytest.approx(.7)
    assert any("削平段" in w for w in trial["warnings"])
    assert any("悬空" in w for w in trial["warnings"])
    trial = calc.run("seat_fit", dict(inputs, axial_offset_bound_mm=22))
    assert any("重叠" in w for w in trial["warnings"])
    assert any("侵入" in w for w in trial["warnings"])
