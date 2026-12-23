import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.adjustable_plate import AdjustablePlate, design_adjustable_plate
from cadmcp.gateway.checked_build import CheckedBuild
from cadmcp.gateway.server import init
import retired_entries as retired


def design():
    tracks = [dict(group=k, centers_mm=[[x, 1]], rod_centers_mm=[[x, 1]], angle_deg=angle, rod_max_mm=6,
                   width_error_mm=.1, pitch_error_mm=.1, slot_position_mm=[.05, .05],
                   rod_position_mm=[.05, .05], clearance_mm=.1) for k, x, angle in [("X", -20, 0), ("Y", 20, 90)]]
    return dict(basis="translation test", currency="CNY", blank=dict(
        kind="part", name="Plate", part_no="T", title="trial", material="Q235", material_density_kg_m3=7850,
        surface_treatment="无", base=dict(type="extrude", thickness=8,
                                       profile=dict(shape="rect", width=90, height=58, corner_radius=2)),
        features=[dict(feature="hole", type="simple", name="Datum", size=6, positions=[[0, 0]])]),
        tracks=tracks, vertices_mm=[[4, 2], [-4, 2], [-4, -2], [4, -2]],
        methods=[dict(code="A", basis="tooling", widths_mm=dict(X=10.5, Y=14.5))],
        pitch_step_mm=.25, min_web_mm=2, retained_web_mm=2, outline_loss_mm=.1, retained_hole_loss_mm=.1)


def solve(req):
    return design_adjustable_plate(AdjustablePlate.model_validate(req))


def test_pitch_from_most_demanding_corner_and_rounding():
    req = design()
    r = solve(req)
    assert r["trial_code"] == "A" and not r["selection_review"]["preferred"]
    assert not any(r[k] for k in ("native_verified", "motion_authorized", "production_release", "purchase_authorized"))
    x, y = r["methods"]["A"]["groups"].values()
    assert (x["minimum_width_mm"], y["minimum_width_mm"]) == (10.5, 14.5)
    assert (x["minimum_pitch_mm"], y["minimum_pitch_mm"]) == (8.3, 4.3)
    assert (x["pitch_mm"], y["pitch_mm"]) == (8.5, 4.5)
    assert x["remaining_gap_mm"] == y["remaining_gap_mm"] == .1
    build = CheckedBuild(change_id="demo", steps=r["trial_steps"])
    assert build.steps[0].expect.volume_mm3 > 0
    assert build.steps[1].spec.title_block["designer"] == "AI"
    assert build.steps[1].expect.pdf_pages == 1
    assert len(build.steps[0].spec.features) == 3 and len(req["blank"]["features"]) == 1
    req["methods"][0]["widths_mm"]["X"] -= .001
    bad = solve(req)
    assert not bad["trial_steps"] and bad["methods"]["A"]["holds"] == ["transverse_clearance"]


def test_oblique_and_zero_in_the_required_hull():
    req = design()
    for slot in req["tracks"]:
        slot.update(angle_deg=45, rod_position_mm=[0, 0], slot_position_mm=[0, 0])
    req["vertices_mm"] = [[5, 5]]
    req["methods"][0]["widths_mm"] = dict(X=6.5, Y=6.5)
    data = solve(req)["methods"]["A"]["groups"]["Y"]
    assert data["minimum_pitch_mm"] == pytest.approx(2*math.sqrt(50)-.1)
    assert data["pitch_mm"] == 14.25
    req["tracks"][0]["rod_centers_mm"] = [[-20, 2]]
    assert not solve(req)["trial_steps"]


def test_round_alternative_needs_diagonal_room():
    req = design()
    req["vertices_mm"] = [[1, 1]]
    req["methods"][0].update(widths_mm=dict(X=9, Y=9), round_groups=["X", "Y"])
    a = solve(req)
    assert not a["trial_steps"] and a["methods"]["A"]["holds"] == ["round_clearance"]
    req["methods"][0]["widths_mm"] = dict(X=9.5, Y=9.5)
    b = solve(req)
    assert b["trial_steps"][0]["spec"]["features"][1]["type"] == "simple"
    assert not any("槽长" in n for n in b["trial_steps"][1]["spec"]["notes"])
    req["tracks"][0].update(existing_width_mm=6, existing_pitch_mm=2)
    with pytest.raises(ValueError, match="distinct new groups"):
        solve(req)


def test_preserve_track_length_wall_and_existing_bores():
    req = design()
    req["tracks"][0].update(existing_width_mm=9, existing_pitch_mm=12)
    r = solve(req)
    assert r["existing"]["X"]["holds"] == ["transverse_clearance"]
    assert r["methods"]["A"]["groups"]["X"]["pitch_mm"] == 12
    req["tracks"][0]["existing_width_mm"] = 11
    assert "would_add_material" in solve(req)["methods"]["A"]["holds"]
    req = design()
    req["blank"]["features"][0]["positions"] = [[0, 25]]
    assert "retained_web" in solve(req)["methods"]["A"]["holds"]
    req["blank"]["features"][0]["positions"] = [[-7, 1]]
    assert "web" in solve(req)["methods"]["A"]["holds"]


def test_review_and_explicit_trial_do_not_promote_failed_method():
    req = design()
    method = req["methods"][0]
    method.update(safety="pass", residual_risk=2, total_cost_minor=50, manufacturing_difficulty=1,
                  installation_difficulty=1)
    req["methods"].append(dict(method, code="B", residual_risk=1, total_cost_minor=200))
    r = solve(req)
    assert r["selection_review"]["preferred"] == ["B"]
    assert r["trial_code"] == "B"
    method.update(safety="fail")
    req["trial_code"] = "A"
    assert not solve(req)["trial_steps"]
    req["methods"][1]["total_cost_minor"] = None
    assert not solve(req)["selection_review"]["preferred"]


def test_source_and_export_match_through_gateway(tmp_path, svc):
    pytest.importorskip("OCP")
    svc.policy.read_allow.append(tmp_path)
    api = retired.init(svc)
    req = design()

    def call():
        out = asyncio.run(api.call_tool("cad_design_adjustable_plate", dict(request=req, export_step=True)))
        return out.structured_content

    first = call()
    assert first["ok"], first
    trial = first["trial_step"]
    assert len(trial["openings"]) == 3
    data = base64.b64decode(trial["step_base64"])
    assert hashlib.sha256(data).hexdigest() == trial["sha256"]
    file = tmp_path/"reference.step"
    file.write_bytes(data)
    req["reference"] = dict(file=str(file), sha256=trial["sha256"])
    for track, row in zip(req["tracks"], first["methods"]["A"]["groups"].values()):
        track.update(existing_width_mm=row["width_mm"], existing_pitch_mm=row["pitch_mm"])
    req["methods"][0]["widths_mm"]["X"] += .5
    second = call()
    assert second["ok"] and second["reference"]["same_geometry"]
    assert second["trial_step"]["removed_mm3"] > 0
    assert not second["trial_step"]["material_added"]
    req["blank"]["features"][0]["positions"] = [[0, .5]]
    assert not call()["ok"]
    req["reference"]["sha256"] = "0"*64
    assert not call()["ok"]
