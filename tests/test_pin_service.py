import base64
import copy
import hashlib
from pathlib import Path

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前
from pydantic import ValidationError

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import identity, translate
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.socket_head import socket_head
from cadmcp.learn.step_change import _cut_shape
from cadmcp.learn.step_pair import _mounted, _read
from cadmcp.learn.stepped_plate import _slot
from cadmcp.pin_service import PinService
from test_adjuster_relief import invoke
from test_backed_fastening import _pin, request_data  # noqa: F401
from test_backed_joint import _cut
from test_backed_loads import group  # noqa: F401
from test_backed_pins import _box
from test_captive_bracing import sample


@pytest.fixture
def service(group, tmp_path):
    t = sample(group, tmp_path)
    t.update(service="withdraw_backing", service_clearance_mm=.1)
    j = t["template"]["joint"]
    plate, rear = [_read(Path(j[k]["part"]["file"]).read_bytes()) for k in ("tapped", "backing")]
    sites = []
    for x in (-39., 39.):
        for size, thickness in [(3.6, 8.), (7., 2.5)]:
            cutter = _slot((x, -2.), (x, 2.), size/2, thickness)
            plate = _solid(_cut_shape(plate, _mounted(cutter, translate(0., 0., -8.)[:3])))
        rear = _cut(rear, (x, 0, -1), 1.25, 9)
        sites.append(dict(slot_mm=[x, 0], screw_axis_mm=[x, 0]))
    j["tapped"]["part"] = _pin(tmp_path, "slotted", plate)
    j["backing"]["part"] = _pin(tmp_path, "receiver", rear)
    j["neighbors"]["table"] = dict(part=_pin(tmp_path, "fixed", _box(-45, -30, 7, 90, 60, 2)), pose=identity())
    bolt = socket_head(3., 9., 6., 3., head_chamfer=.2, tip_chamfer=.25, key_width=2.5,
                       key_depth=1.4, key_point=.5)
    mount = dict(plate=j["tapped"], receiver=j["backing"], screw=_pin(tmp_path, "cap", bolt),
                 basis="hypothesis", thread="M3", sites=sites, direction_xy=[0, 1], target_mm=[-1, 1],
                 rod_max_mm=3., head_max_mm=6., head_height_max_mm=3., width_loss_mm=0., pitch_loss_mm=0.,
                 depth_loss_mm=0., position_error_mm=[0., 0.], radial_clearance_mm=.1, face_reserve_mm=.1)
    tools = dict(basis="gauges", socket_flats_min_mm=2.48, straight_start_mm=.25, straight_end_mm=1.35,
                 insertion_mm=1.1, depth_error_mm=.03, engagement_min_mm=.6, bottom_gap_mm=.1,
                 centering_mm=.01, phase_error_deg=.1, passage_gap_mm=.1, withdrawal_mm=3., follow_mm=18.,
                 drivers=[dict(code=name, flats_max_mm=w, straight_mm=20., cost=0, tail=[])
                          for name, w in [("narrow", 2.4), ("wide", 2.6)]])
    return dict(trial=t, mount=mount, tools=tools, length_error_mm=.1,
                lift_trials_mm=[15., 11., 12.15], snapshot_mm=15.)


def run(q):
    return invoke("cad_compare_pin_service", request=q)


def test_rebuild_release_lift_extract_and_reopen(service, svc):
    r = run(service)
    assert r.get("ok") and r["release"] and r["release"]["common_drivers"] == ["narrow"], str(r)[:500]
    assert r["backing_motion"]["status"] == "blocked"
    assert r["release"]["plate_sha256"] != service["mount"]["plate"]["part"]["sha256"]
    assert r["clear_trials_mm"] == r["stationary_clear_mm"] == [15.]
    assert r["stationary_trials"][-1]["end_gap_mm"] == pytest.approx(3.)
    assert r["independent_pin_support_required"]
    short, tight, clear = r["lifts"]
    assert short["stage"] == "extraction" and tight["stage"] == "side_exit"
    assert len(clear["exit_check"]["paths"]) == 8
    assert clear["min_gap_lower_mm"] == pytest.approx(1.5, abs=2e-6)
    snapshot = r["export"]["lifted"]
    assert snapshot["removed"] == ["release1", "release2"]
    assert snapshot["changes"]["backing"]["dz_mm"] == 0
    assert sum(v["dz_mm"] == -15 for v in snapshot["changes"].values()) == 14
    for stage, count in (("installed", 17), ("lifted", 15)):
        data = r["export"][stage]
        assert len(data["members"]) == count and data["same_solids"]
        assert hashlib.sha256(base64.b64decode(data["step_base64"])).hexdigest() == data["sha256"]
    assert not svc.sessions and not r["selection_review"]["preferred"]
    assert not any(r[k] for k in ("service_verified", "strength_verified", "motion_authorized",
                                  "assembly_authorized", "production_release", "purchase_authorized"))


def test_post_extraction_lateral_obstacle(service, tmp_path):
    fixed = service["trial"]["template"]["joint"]["neighbors"]
    fixed["rail"] = dict(part=_pin(tmp_path, "rail", _box(-48, -10, -13, 2, 6, 10)), pose=identity())
    r = run(dict(service, lift_trials_mm=[15.]))
    for trial in (r["lifts"][0], r["stationary_trials"][0]):
        assert trial["status"] == "blocked" and trial["stage"] == "side_exit"
        assert trial["exit_check"]["paths"][-1]["path"]["witness"]["obstacle"] == "neighbor:rail"
    assert r["export"] is None


def test_no_common_tool_no_lift(service):
    service["tools"]["drivers"].pop(0)
    r = run(service)
    assert "no_common_driver" in r["release"]["issues"]
    assert not r["lifts"] and not r["export"]


def test_explicit_service_registration(service):
    for key in ("plate", "receiver"):
        changed = copy.deepcopy(service)
        changed["mount"][key] = dict(changed["mount"][key], pose=translate(.1, 0, 0))
        with pytest.raises(ValidationError):
            PinService.model_validate(changed)
    for change in [dict(lift_trials_mm=[15., 15.]), dict(snapshot_mm=9.),
                   dict(trial=dict(service["trial"], export_code=None))]:
        with pytest.raises(ValidationError):
            PinService.model_validate(dict(service, **change))


def test_pin_service_activity(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["pin-service"])
    assert "cad_compare_pin_service" in plan["activities"]["suggested_tools"]
    assert "cad_compare_pin_service" in str(invoke("cad_get_workflow", topics=plan["topics"]))
