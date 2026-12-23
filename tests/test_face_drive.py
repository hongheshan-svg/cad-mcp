"""Registration, alternate tool paths and counterexamples with an occupied slot."""
import base64
import hashlib

import pytest

pytest.importorskip("OCP")
from cadmcp.face_drive import FaceDrive
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.face_drive import review_face_drive
from cadmcp.learn.port_body import _cut
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_pair import _bounds
from test_face_drive_slot import slotted
import retired_entries as retired


@pytest.fixture(scope="module")
def scene():
    nut = _cut(slotted(), _box(-1, 13, -10, 10, 8, 10))
    nut = _cut(nut, _box(-1, 13, -10, 10, -10, -8))
    shaft = _cylinder((0, 0, 0), (1, 0, 0), 4, -18, 12)
    # One obstruction on the handle's rotation, one on the reverse insertion.
    models = dict(rod=shaft, nut=nut, rail=_box(4, 8, 33, 37, 33, 37), stop=_box(4, 8, -45, -40, -2, 2))
    _, data = _roundtrip(models)
    q = dict(basis="synthetic", bounds_mm={k: _bounds(s) for k, s in models.items()},
             source=dict(file="trial.step", sha256=hashlib.sha256(data).hexdigest()), axis_mm=[0, 0],
             pilot_mm=6.8, shaft_mm=8, thickness_mm=2.5, width_mm=16, length_mm=35,
             nose_mm=2.5, throat_mm=1.5, openings_mm=[8.2, 9, 11], trial_mm=9,
             required_land_mm=3, required_gap_mm=.15, phase_error_deg=.5, pull_mm=60,
             holder_diameter_mm=24, holder_length_mm=55, material="SUS304", part_no="trial",
             side=dict(basis="gauge", across_mm=16, opening_mm=16.4, thickness_mm=6,
                       width_mm=30, length_mm=85, nose_mm=6, throat_mm=11, offset_mm=6, bearing_mm=5))
    return q, data


def run(scene, **kw):
    q, data = scene
    return review_face_drive(FaceDrive.model_validate(q | kw), lambda ref: data)


def test_inserted_but_cannot_turn(scene):
    r = run(scene, include_step=True)
    assert not r["issues"] and not r["tool_authorized"] and not r["purchase_authorized"]
    assert not r["motion_authorized"] and not r["production_release"]
    assert r["flat"]["sweep"]["checks"]["rod"]["common_mm3"] > 0
    assert r["phase"]["contact_deg"] == pytest.approx(1.79518, abs=.00001)
    assert .71 < r["phase"]["clearance_deg"] < .72
    side, opposite = r["side"]["paths"]
    assert side["sweep"]["clear"] and "stop" in opposite["sweep"]["blocked"]
    assert any(s["turn_deg"] == 45 and "rail" in s["check"]["blocked"] for s in side["probes"])
    assert not r["side"]["turn_verified"]
    assert r["job"]["volume_mm3"] == pytest.approx((35*16-9*4)*2.5)
    for key, count in (("gauge", 1), ("installed", 5)):
        item = r[key]
        assert item["readback"] and item["solid_count"] == count
        assert hashlib.sha256(base64.b64decode(item["step_base64"])).hexdigest() == item["sha256"]


@pytest.mark.parametrize("kw,reason", [
    (dict(trial_mm=8.2), "insertion"), (dict(trial_mm=11), "short_flank"),
    (dict(nose_mm=3.1), "insertion"), (dict(phase_error_deg=1.), "slot_alignment"),
    (dict(throat_mm=.1), "insertion"),
])
def test_rejects_unusable_gauge(scene, kw, reason):
    r = run(scene, **kw)
    assert reason in r["issues"]
    assert not {"job", "installed", "gauge"} & r.keys()


def test_wrong_registration_or_flats(scene):
    q, _ = scene
    with pytest.raises(ValueError):
        run(scene, shaft_mm=7.5)
    with pytest.raises(ValueError):
        run(scene, bounds_mm=q["bounds_mm"] | dict(rod=q["bounds_mm"]["nut"]))
    r = run(scene, side=q["side"] | dict(across_mm=15))
    assert "unconfirmed_flats" in r["side"]["issues"]
    assert not r["issues"] and "step_base64" not in r["installed"]


def test_mcp_handles_intermediate_obstacle_and_wrong_source(scene, tmp_path, monkeypatch):
    import asyncio
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.learn.step_pair import _write_step

    q, data = scene
    policy = Policy(tmp_path/"work", tmp_path/"hold", read_allow=[tmp_path])
    monkeypatch.setattr(server, "_svc", CadService(policy, []))
    file = tmp_path/"trial.step"
    file.write_bytes(data)
    q = q | dict(source=q["source"] | dict(file=str(file)))

    async def call(query):
        args = dict(request=query, solidworks_plan=True)
        return (await retired.mcp.call_tool("cad_check_face_drive", args)).structured_content

    trial = asyncio.run(call(q))
    assert trial["ok"] and trial["status"] == "hold"
    assert trial["solidworks"]["save_target"] == "FaceSlotGauge_Review.SLDDRW"
    # Outside either end position of the holder and outside the blade's swept radius.
    rail = tmp_path/"rail.step"
    b = _write_step(_box(70, 75, 10, 11, -1, 1))
    rail.write_bytes(b)
    extra = dict(part=dict(file=str(rail), sha256=hashlib.sha256(b).hexdigest()), pose=translate(0., 0., 0.))
    stopped = asyncio.run(call(q | dict(surrounding=dict(fixture=extra), holder_length_mm=10)))
    assert stopped["ok"] and stopped["issues"] == ["holder_path"] and "solidworks" not in stopped
    assert stopped["holder"]["blocked"] == ["fixture"]
    async def summary(query):
        return (await retired.mcp.call_tool("cad_check_face_drive", dict(request=query))).structured_content

    small = asyncio.run(summary(q | dict(trial_mm=8.2)))
    assert small["summary"] and small["issues"] == ["insertion"]
    assert "rod" in small["options"][0]["blockers"] and "rod" in small["flat_blockers"]
    assert small["pending"] == trial["pending"] and not small["production_release"]
    assert "rail" in small["side"]["paths"][0]["probes"][2]["blockers"]
    assert "job" not in small and "solidworks" not in small
    file.write_bytes(b)
    failed = asyncio.run(call(q))
    assert not failed["ok"] and "job" not in failed
