import base64
import hashlib
import math

import pytest

from test_saddle_joint import fixture, run

pytest.importorskip("OCP")


def study():
    good = dict(foot_diameter_mm=7.2, foot_height_mm=1.2, flange_diameter_mm=9.2,
                flange_height_mm=1.8, bore_mm=5.1)
    return dict(part_no="TEST-COLLAR", material="SUS304", surface_treatment="trial", revision="T1",
                shank_min_mm=5., minimum_land_mm=.3, radial_error_mm=.02, height_error_mm=.05, export="ok",
                options=dict(ok=good, thin=dict(good, foot_diameter_mm=7.12),
                             wide=dict(good, foot_diameter_mm=7.7),
                             small=dict(good, flange_diameter_mm=8.6),
                             loose=dict(good, bore_mm=6.0),
                             tight=dict(good, bore_mm=5.04)))


def test_original_holes_collar_and_native_plan(tmp_path, svc, monkeypatch):
    from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.learn.step_pair import _bounds, _mounted, _read

    q = fixture(tmp_path, svc, monkeypatch, lip=.7)
    report = run(dict(q, collars=study(), lengths_mm=[12., 14., 16., 17.]))
    assert report["ok"], report
    assert "head_sweep" in report["current"]["issues"] and not report["trial"]
    assert report["lengths"][2]["closed_gap_reserve_mm"] < 0
    result = report["collars"]
    assert result["flat_radius_mm"] == pytest.approx(4.)
    assert not result["closure_motion_verified"] and not result["production_release"]
    for key, reason in [("thin", "thin_wall"), ("wide", "foot_off_flat"), ("small", "head_overhang"),
                        ("loose", "bearing_land"), ("tight", "bore_clearance")]:
        assert reason in result["options"][key]["issues"]
    row = result["options"]["ok"]
    assert row["issues"] == [] and row["reversed_overlap_mm3"] > 0
    assert row["foot_od_min_mm"] == pytest.approx(7.18)
    assert row["foot_od_flat_limit_mm"] == pytest.approx(7.62, abs=1e-4)
    assert [item["eligible"] for item in row["lengths"]] == [False, True, True, False]
    assert row["lengths"][2]["projection_mm"] == pytest.approx([9.5, 12.1])
    trial = result["trial"]
    job = trial["job"]
    data = base64.b64decode(trial["step_base64"])
    assert hashlib.sha256(data).hexdigest() == trial["sha256"]
    lo, hi = _bounds(_mounted(_read(data), trial["pose"][:3]))
    assert lo == pytest.approx((-4.6, -3., -4.6)) and hi == pytest.approx((4.6, 0., 4.6))
    assert job["drawing"]["title_block"]["designer"] == "AI"
    assert job["volume_mm3"] == pytest.approx(math.pi*(3.6**2*1.2+4.6**2*1.8-2.55**2*3))
    spec = PartSpec(**job["part"])
    part = resolve_part(spec)
    assert compile_part(spec, part)
    from cadmcp.detailing import shaft_axis_segments
    plan = plan_part_drawing(DrawingSpec(**job["drawing"]), part, frame_left_mm=25)
    operations = compile_model_drawing(plan, "SaddleCollar.SLDPRT", part, {}, "cut")
    assert "record_shaft_drawing" in {op.op for op in operations}
    assert sum(op.op == "shaft_dimension" and "managed" in op.args for op in operations) == 6
    assert plan.scale == 20
    axis = shaft_axis_segments(part, plan.views[0])
    assert axis[0][0][0] >= 25 and axis[-1][1][0]-axis[0][0][0] == pytest.approx(66.)


def test_no_export_for_unsupported_or_blocked_collar(tmp_path, svc, monkeypatch):
    from test_guide_travel import box
    from test_module_board import _write
    from cadmcp.ir.assembly_resolve import identity

    q = fixture(tmp_path, svc, monkeypatch, lip=.7)
    barrier = dict(part=_write(tmp_path/"block.step", box(-1, -19, -1, 2, 2, 2)), pose=identity())
    for extra, reason in [(dict(obstacles={"wall": barrier}), "neighbor_access"),
                          (dict(approach_mm=21.), "short_approach"), (dict(lengths_mm=[12.]), "no_length")]:
        result = run(dict(q, collars=study(), **extra))["collars"]
        assert reason in result["options"]["ok"]["issues"] and not result["trial"]
    from cadmcp.saddle_joint import CollarStudy
    with pytest.raises(ValueError, match="declared collar"):
        CollarStudy(**dict(study(), export="unknown"))
    loose = run(dict(q, collars=dict(study(), shank_min_mm=4.5)))["collars"]
    assert "foot_off_flat" in loose["options"]["ok"]["issues"] and not loose["trial"]
    through = fixture(tmp_path, svc, monkeypatch, through=True)
    assert not run(dict(through, collars=study()))["ok"]
