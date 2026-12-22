import base64
import hashlib

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.slot_mount import SlotMount, SlotShiftRequest
from test_slotted_angle_step import _spec


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def case(tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.folded_angle import export_angle
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape
    from cadmcp.learn.step_pair import _write_step

    svc = CadService.from_config(None, None, str(tmp_path/"work"))
    svc.policy.read_allow.append(tmp_path)
    job = DrawingJob(part=_spec(), drawing=DrawingSpec(model="Angle", title_block={"designer": "Old"}))
    original, source, ref = [tmp_path/n for n in ("part.step", "job.json", "ref.step")]
    source.write_text(job.model_dump_json(), encoding="utf8")
    original.write_bytes(base64.b64decode(export_angle(resolve_part(job.part))["step_base64"]))
    point = (8.4, -25, 17)
    bore = _cylinder(point, (0, 1, 0), 3, -3, 1)
    ref.write_bytes(_write_step(_solid(_cut_shape(_box(-15, 25, -27, -25, 0, 30), bore))))
    identity = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
    mount = SlotMount(basis="fixture", reference_configuration="default", reference_sha256=_sha(ref),
                      reference_to_assembly_mm=identity, plate_to_assembly_mm=identity,
                      travel_direction_plate=[0, 0, 1], trial_rod_diameter_mm=4.6,
                      rims=[dict(name="fixture", contact_mm=point, back_mm=(8.4, -27, 17),
                                 axis=[0, 1, 0], radius_mm=3)])
    request = SlotShiftRequest(baseline_file=str(source), baseline_sha256=_sha(source), reference_file=str(ref),
                               part_no="Test-Shift", grid_mm=.01, min_web_mm=1, web_loss_mm=.2)
    def run(**changes):
        compare = changes.pop("after", original)
        return svc.compare_step_slots(str(original), str(compare), _sha(original), _sha(compare), "fixture",
                                      mount=changes.pop("mount", mount),
                                      shift_trial=request.model_copy(update=changes))
    return run, mount, source, job


def test_rebuild_shifted_trial(case):
    run, _, source, job = case
    result = run()
    trial = result["shift_trial"]
    assert "before_mount_review" in result["issues"]
    assert trial["geometry_verified"] and not trial["issues"]
    assert not trial["production_release"] and not trial["native_verified"]
    assert "step_base64" not in trial and trial["matches_after"] is None
    assert trial["shift_plate_mm"] == pytest.approx([.4, 0, 0])
    probe, = trial["nominal_rod_overlap"]
    assert probe["before_mm3"] > 0 and not probe["after_mm3"]
    new = DrawingJob.model_validate(trial["jobs"][0])
    assert new.drawing.title_block == {"designer": "AI", "revision": "TRIAL"}
    assert resolve_part(new.part).holes[1].instances[0].uv == pytest.approx((8.4, 17))
    assert DrawingJob.model_validate_json(source.read_bytes()) == job


def test_hold_web_or_wrong_target(case, tmp_path):
    run, _, _, _ = case
    assert run(grid_mm=2)["shift_trial"]["issues"] == ["no_grid_shift"]
    report = run(min_web_mm=50, export_step=True)["shift_trial"]
    assert "insufficient_web" in report["issues"] and not report["jobs"] and not report["geometry_verified"]
    assert report["review_spec"] and report["step_base64"]
    other = tmp_path/"other.step"
    other.write_bytes((tmp_path/"ref.step").read_bytes())
    mismatch = run(after=other)["shift_trial"]
    assert "after_step_mismatch" in mismatch["issues"] and not mismatch["jobs"]


def test_summary_keeps_blocks_and_omits_payloads(case):
    run, _, _, _ = case
    result = run(summary_only=True, min_web_mm=50)
    assert "before" not in result and result["mount_issues"]["before"] == ["trial_rod_interference"]
    assert result["mount_issues"]["after"] == result["mount_issues"]["before"]
    trial = result["shift_trial"]
    assert trial["job_count"] == 0 and "insufficient_web" in trial["issues"]
    assert "jobs" not in trial and "documents" not in trial["preflight"]
    assert "step_base64" not in trial and "review_spec" not in trial


def test_source_checks(case):
    run, mount, source, job = case
    with pytest.raises(CadError, match="digest"):
        run(baseline_sha256="0"*64)
    with pytest.raises(CadError, match="digest"):
        run(mount=mount.model_copy(update={"reference_sha256": "0"*64}))
    with pytest.raises(CadError, match="part number"):
        run(part_no=job.part.part_no)
    wrong = mount.model_copy(deep=True)
    wrong.rims[0].radius_mm = 2.9
    with pytest.raises(CadError, match="unique mounting bore"):
        run(mount=wrong)
    job.part.features[0].size = 4.1
    source.write_text(job.model_dump_json(), encoding="utf8")
    with pytest.raises(CadError, match="does not reconstruct"):
        run(baseline_sha256=_sha(source))
