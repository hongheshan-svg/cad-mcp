"""An interface trial must describe both actual shoulders, including in the drawing."""
import inspect
import json
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.adapters.solidworks.executor import SwExecutor
from cadmcp.detailing import plan_part_drawing
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.sw_preflight import preflight
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.link_gauge import link_gauge_job


def _job(**updates):
    params = dict(part_no="TEST-COUPON-01", length_mm=70., width_mm=20., thickness_mm=14.,
                  pitch_mm=50., bore_mm=8.4, counterbore_mm=14., depth_mm=8.5, material="SUS304")
    return json.loads(json.dumps(link_gauge_job(**(params | updates)), allow_nan=False))


def test_registered_dimensions_keep_open_warnings():
    job = _job()
    assert job["centers_xy_mm"] == [[-25, 0], [25, 0]]
    assert job["seating_z_mm"] == 0 and job["shoulder_z_mm"] == 5.5 and job["opening_z_mm"] == 14
    assert job["margins"] == dict(end_mm=3., side_mm=3., between_mm=36., shoulder_mm=2.8, web_mm=5.5)
    expected = 70*20*14 - 2*math.pi*(7**2*8.5 + 4.2**2*5.5)
    assert job["volume_mm3"] == pytest.approx(expected)
    assert job["mass_kg"] == pytest.approx(expected * 7930e-9)
    assert job["checks"]["passed"] and job["checks"]["warnings"] == 2
    assert [f["rule"] for f in job["checks"]["findings"] if f["severity"] == "warning"] == ["R002"]*2
    assert not any(job[k] for k in ("native_executed", "strength_verified", "seating_verified",
                                    "purchase_authorized", "production_release"))


def test_native_section_and_table_queue(svc):
    job = _job()
    drawing = DrawingJob(part=job["part"], drawing=job["drawing"])
    report = preflight(svc, [drawing], None, None, 25.)
    assert report["status"] == "compiled" and not report["native_executed"]
    part, sheet = report["documents"]
    assert part["operations"]["extrude_cut"] == 2
    assert sheet["designer"] == "AI" and sheet["operations"]["section_cut"] == 1
    cut, = sheet["section_scope"]["cuts"]
    assert cut["kind"] == "full" and cut["parent"] == "top"
    assert [list(h["entry_mm"]) for h in cut["axial_counterbores"]] == [[-25, 0, 14], [25, 0, 14]]
    for item in cut["axial_counterbores"]:
        assert [a[2] for a in item["wall_points_mm"][0]] == [14, 5.5, 5.5, 0]
    session = svc.change_begin("Gauge")["change_id"]
    result = build_checked(svc, CheckedBuild(change_id=session, steps=job["steps"], dry_run=True))
    assert result["ok"] and result["dry_run"] and not svc._models()
    assert result["steps"][1]["depends_on"] == [drawing.part.name]
    assert result["steps"][0]["estimate"]["volume_mm3"] == pytest.approx(job["volume_mm3"])


def test_pitch_revision_updates_positions_notes_and_table():
    job = _job(length_mm=80, width_mm=26)
    job["part"]["parameters"]["Pitch"] = 56.
    item = DrawingJob(part=job["part"], drawing=job["drawing"])
    resolved = resolve_part(item.part)
    assert [tuple(i.uv) for i in resolved.holes[0].instances] == [(-28., 0.), (28., 0.)]
    plan = plan_part_drawing(item.drawing, resolved, frame_left_mm=25.)
    plan.name = item.drawing.name
    ops = compile_part(item.part, resolved) + compile_model_drawing(plan, item.part.name+".SLDPRT", resolved, {}, "cut")
    for op in ops:
        inspect.signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    title, = [o.args["expected"] for o in ops if o.op == "record_title_metadata"]
    assert title["DesignedBy"] == "AI" and title["PartNo"] == item.part.part_no
    export = ops[-1].args
    assert export["required"] and export["reopen_saved"]
    assert any("孔距 56" in s and "禁止加工" in s for s in export["expected_notes"])
    sizes = export["expected_hole_table"]["rows"]
    assert [row[:3] for row in sizes] == [["A1", "12", "13"], ["A2", "68", "13"]]
    assert all("Φ8.4 通" in row[3] and "Φ14深8.5" in row[3] for row in sizes)


@pytest.mark.parametrize("change", [dict(depth_mm=14), dict(pitch_mm=14), dict(width_mm=14),
                                    dict(length_mm=64), dict(counterbore_mm=8.4), dict(bore_mm=True),
                                    dict(pitch_mm=float("nan")), dict(material=""), dict(part_no=" ")])
def test_interface_rejects_unusable_inputs(change):
    with pytest.raises(ValueError):
        _job(**change)


def test_independent_step_roundtrip():
    pytest.importorskip("OCP")
    from cadmcp.learn.counterbore_plate import export_counterbore_plate

    job = _job()
    reading = export_counterbore_plate(resolve_part(PartSpec.model_validate(job["part"])))
    assert reading["passed"] and not reading["native_verified"] and not reading["source_checked"]
    assert reading["volume_mm3"] == pytest.approx(job["volume_mm3"], abs=1e-6)
    assert sorted(list(b["center_mm"]) for b in reading["holes"]) == job["centers_xy_mm"]
    for bore in reading["holes"]:
        assert bore["through"] and bore["face"] == "top" and bore["diameter_mm"] == 8.4
        assert tuple(bore["counterbore_mm"]) == (14, 8.5)
