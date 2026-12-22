"""The same plate may have a verified shape and unverified thread callouts."""
import base64
import hashlib
import math
from pathlib import Path

import pytest

from cadmcp.detailing import plan_part_drawing
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.recessed_plate import recessed_geometry
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.recessed_plate import export_recessed_plate
from cadmcp.recessed_trial import RecessedTrial
from cadmcp.render_svg import _pocket_outline, render
from test_adjuster_relief import invoke
from test_recessed_plate import _plate


def test_trial_workflow(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["recessed-plate"])
    assert plan["activities"]["suggested_tools"] == ["cad_rebuild_recessed_plate", "cad_plan_trial_project"]
    text = str(invoke("cad_get_workflow", topics=plan["topics"]))
    assert "cad_rebuild_recessed_plate" in text and "trial_to_assembly" in text


def _persist(path, part):
    raw = base64.b64decode(export_recessed_plate(part)["step_base64"])
    path.write_bytes(raw)
    return dict(file=str(path), sha256=hashlib.sha256(raw).hexdigest())


@pytest.fixture
def trial(tmp_path, svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    ref = _persist(tmp_path/"plate.step", _plate(clip=3))
    return dict(plate=dict(part=ref, pose=[[1, 0, 0, 3], [0, -1, 0, 5], [0, 0, -1, 9], [0, 0, 0, 1]]),
                material="Q235", title="Mount", part_no="TEST-TRIAL", project="Study",
                sheet="A3", surface_treatment="待核", printed_mass=dict(mass_kg=1., increment_kg=.01),
                bores=[dict(kind="through_tap", basis="confirmed", thread="M10", diameter_mm=8.5,
                            centers_mm=[[3, 20]]),
                       dict(kind="unconfirmed", basis="pilot", diameter_mm=.1, centers_mm=[[3, 5]])])


def test_rebuild_mounted_plate_and_check_arc_leader(trial, svc):
    r = invoke("cad_rebuild_recessed_plate", request=trial, revised=trial["plate"]["part"])
    assert r["ok"] and r["trial"]["passed"] and r["revised"]["source_checked"] and r["revised"]["passed"]
    assert r["trial_to_assembly"] == trial["plate"]["pose"]
    assert r["status"] == "hold" and not r["production_release"] and not r["native_verified"]
    assert r["issues"] == ["Bore2:unconfirmed", "printed_mass_disagreement"]
    job, = r["jobs"]
    assert job["drawing"]["title_block"]["designer"] == "AI" and not svc.sessions
    spec = PartSpec(**job["part"])
    p = resolve_part(spec)
    assert p.holes[1].type == "tapped" and p.holes[1].instances[0].uv == (0., -15.)
    assert not r["mass_review"]["compatible_with_rounding"]
    d = DrawingSpec(**job["drawing"])
    plan = plan_part_drawing(d, p, frame_left_mm=25)
    leaders = [dim for dim in plan.dims if dim.kind == "callout" and dim.ref.startswith("Seat")]
    note, = leaders
    assert note.text == "2×沉槽 宽16 中心距14 深8" and note.extra["pocket_refs"] == ["Seat1", "Seat2"]
    assert note.at in [(5., 0.), (35., 0.)]
    outline = _pocket_outline(p, p.pockets[1])
    assert min(x for x, y in outline) == 5. and max(x for x, y in outline) == 35.
    assert render(plan, p)[0].count(note.text) == 1
    spec.parameters.update(Pitch=12., SlotX1=-19.)
    modified = resolve_part(spec)
    assert modified.holes[0].instances[0].uv == modified.pockets[0]["profile"].data["center"]
    assert modified.pockets[0]["profile"].data["length"] == 28.


def test_disputed_depth_is_never_promoted_to_a_tapped_hole(trial):
    trial["bores"][0]["depth_notes_mm"] = dict(thread=26, drill=30)
    trial["slot_depth_note_mm"] = 30
    trial["printed_mass"]["mass_kg"] = round(_plate(clip=3).mass_kg, 2)
    report = invoke("cad_rebuild_recessed_plate", request=trial)
    assert report["mass_review"]["compatible_with_rounding"]
    assert report["issues"] == ["slot_depth_disagreement", "Bore1:depth_disagreement", "Bore2:unconfirmed"]
    job, = report["jobs"]
    p = resolve_part(PartSpec(**job["part"]))
    assert p.holes[1].type == "simple" and p.holes[1].drill == 8.5
    assert "禁止投产" in str(job["drawing"]["notes"])


def test_wrong_equal_mass_revision_suppresses_jobs(trial, tmp_path):
    new = _persist(tmp_path/"shifted.step", _plate(clip=3, offset=.2))
    report = invoke("cad_rebuild_recessed_plate", request=trial, revised=new)
    assert report["issues"][-1] == "revised_geometry_mismatch"
    assert not report["jobs"] and not report["uses"] and "step_base64" not in str(report)


@pytest.mark.parametrize("fault", ["missing", "diameter", "duplicate", "pose", "digest"])
def test_require_registered_openings(trial, fault):
    if fault == "missing":
        trial["bores"].pop()
    if fault == "diameter":
        trial["bores"][0]["thread"] = "M8"
    if fault == "duplicate":
        trial["bores"].append(trial["bores"][0])
    if fault == "pose":
        trial["plate"]["pose"][0][3] += .01
    if fault == "digest":
        trial["plate"]["part"]["sha256"] = "f"*64
    assert "error" in invoke("cad_rebuild_recessed_plate", request=trial)


def _rear_trial(trial, sign, *, wrong_face=False):
    from cadmcp.learn.backed_pattern import _replay
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_pair import _read

    # Make the independent source with two nonoverlapping axial cutter spans.
    ref = trial["plate"]["part"]
    source = _read(Path(ref["file"]).read_bytes())
    layers = [(11.4, 0., 3.2), (8., 3.2, 20.)] if not wrong_face else [(8., 0., 16.8), (11.4, 16.8, 20.)]
    body = _replay(source, [((20., 15.), *layer) for layer in layers], restore=False)
    _, raw = _roundtrip({"Plate": body})
    path = Path(ref["file"]).with_name("rear.step")
    path.write_bytes(raw)
    ref.update(file=str(path), sha256=hashlib.sha256(raw).hexdigest())
    trial["plate"]["pose"][1][1] = trial["plate"]["pose"][2][2] = sign
    trial["bores"][0]["centers_mm"] = [[3, 5-15*sign]]
    trial["bores"].append(dict(kind="plain", basis="pin", centers_mm=[[23., 5+15*sign]],
                               diameter_mm=8., rear_counterbore_mm=[11.4, 3.2]))


@pytest.mark.parametrize("sign", [1, -1])
def test_rear_pin_bore_is_opposite_the_slot_head_in_both_poses(trial, sign):
    assert all("rear_counterbore_mm" not in b for b in RecessedTrial(**trial).model_dump(mode="json")["bores"])
    _rear_trial(trial, sign)
    result = invoke("cad_rebuild_recessed_plate", request=trial, revised=trial["plate"]["part"])
    assert result["trial"]["passed"] and result["revised"]["passed"] and not result["production_release"]
    job, = result["jobs"]
    spec = PartSpec(**job["part"])
    p = resolve_part(spec)
    bore = p.holes[-1]
    assert bore.face == "bottom" and bore.cbore == (11.4, 3.2) and bore.drill == 8 and bore.through
    assert bore.instances[0].uv == (20., 15.)
    loss = math.pi*(5.7**2*3.2+4**2*16.8)
    assert p.volume_mm3 == pytest.approx(_plate(clip=3).volume_mm3-loss, abs=1e-7)
    data = recessed_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
    assert data["bores"] == [(0., -15., 8.5), (0., 0., .1),
                             (20., 15., 11.4, 0., 3.2), (20., 15., 8., 3.2, 20.)]
    # The two wide openings overlap only in projection, until the rear shoulder
    # reaches the head slot. Do not count the overlap twice after that edit.
    spec.features[-1].positions = [(20., 13.)]
    p = resolve_part(spec)
    assert recessed_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
    spec.parameters["RearDepth3"] = 12.1
    p = resolve_part(spec)
    assert recessed_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes) is None


def test_wrong_side_and_unregistered_or_incompatible_counterbore_are_rejected(trial):
    _rear_trial(trial, -1, wrong_face=True)
    assert "error" in invoke("cad_rebuild_recessed_plate", request=trial)
    trial["bores"][-1]["kind"] = "through_tap"
    with pytest.raises(ValueError):
        RecessedTrial(**trial)
    trial["bores"][-1].update(kind="plain", thread="M10")
    with pytest.raises(ValueError):
        RecessedTrial(**trial)
    trial["bores"][-1].pop("thread")
    trial["bores"][-1].pop("rear_counterbore_mm")
    assert "error" in invoke("cad_rebuild_recessed_plate", request=trial)
