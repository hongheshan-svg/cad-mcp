import asyncio
import base64
import hashlib

import pytest

from cadmcp.beam_hook import BeamHook, plan_beam_hook
from cadmcp.gateway import server
from cadmcp.gateway.checked_build import CheckedBuild
from cadmcp.library import Library
from cadmcp.socket_group import SocketGroup, plan_socket_group
from test_beam_hook import setup_case

CODE = "SHCS-M6x16"


def case():
    data = setup_case()
    data.pop("grip")
    steps = plan_beam_hook(BeamHook.model_validate(data))["trial_steps"]
    return dict(basis="trial only", parts=[s["spec"] for s in steps[:4]], assembly=steps[4]["spec"],
                copies=2, currency="CNY", tool_radius_mm=12, tool_depth_mm=70, tip_gaps_mm=[2, 8],
                clearance_mm=.2, length_error_mm=0, radial_loss_mm=0, feed_from="+X",
                trial_code=CODE, trial_material="45",
                pairs=[dict(tap="Side"+k, plate="Hook"+k, count=2, minimum_mm=6.75,
                            outside_limit_mm=15, loss_mm=1, plate_error_mm=0, tap_error_mm=0) for k in "AB"])


def plan(lib=None, **kw):
    return plan_socket_group(SocketGroup.model_validate({**case(), **kw}), lib or Library.default(), {})


def test_common_length_precedence_and_trial():
    r = plan()
    assert r["quantity"] == 8 and r["per_assembly"] == 4
    assert r["length_interval_mm"] == dict(lower_inclusive=13.75, upper_exclusive=29, feasible=True)
    assert r["trial_candidates"] == [CODE] and not r["selection_review"]["preferred"]
    assert not any(r[f] for f in ("production_release", "thread_verified", "purchase_authorized", "native_verified"))
    assert "missing_socket_profile" in r["candidates"]["SHCS-M6x20"]["holds"]
    assert "thread_diameter" in r["candidates"]["SHCS-M8x20"]["holds"]
    near, far = r["candidates"][CODE]["options"]
    assert len(near["must_precede"]) == 2 and not far["must_precede"]
    reverse = plan(feed_from="-X")["candidates"][CODE]["options"][0]
    assert set(reverse["must_precede"]) == {(b, a) for a, b in near["must_precede"]}
    for a, b in near["must_precede"]:
        assert near["order"].index(a) < near["order"].index(b)
    checked = CheckedBuild(change_id="trial", dry_run=True, steps=r["trial_steps"])
    assert len(checked.steps) == 10 and len(checked.steps[4].spec.components) == 10
    assert all(s.expect.volume_mm3 for s in checked.steps[:4]) and checked.steps[4].expect.bbox_mm
    assert all(s.spec.title_block["designer"] == "AI" and s.expect.pdf_pages == 1 for s in checked.steps[5:])


@pytest.mark.parametrize("args,reason", [
    (dict(tool_depth_mm=215), "no_access_order"), (dict(feed_from="+Y"), "no_access_order"),
    (dict(radial_loss_mm=.1), "radial_clearance"), (dict(length_error_mm=2.26), "engagement")])
def test_no_trial_on_shortfall(args, reason):
    r = plan(**args)
    assert not r["trial_steps"] and reason in r["candidates"][CODE]["holds"]


def test_joint_schedule_and_strict_limits():
    pairs = case()["pairs"]
    assert plan(pairs=[dict(pairs[0], tap_error_mm=.25), pairs[1]])["trial_steps"]
    pairs[0]["tap_error_mm"] = .26
    assert "insufficient_tapped_wall" in plan(pairs=pairs)["holds"]
    pairs[0].update(tap_error_mm=0, outside_limit_mm=2)
    assert "exposure" in plan(pairs=pairs)["candidates"][CODE]["holds"]
    pairs[0]["count"] = 1
    with pytest.raises(ValueError, match="hole count"):
        plan(pairs=pairs)
    with pytest.raises(ValueError, match="duplicate"):
        plan(pairs=pairs*2)
    with pytest.raises(ValueError, match="exactly once"):
        plan(parts=case()["parts"][:-1])
    with pytest.raises(ValueError, match="unknown plate"):
        plan(pairs=[dict(pairs[0], tap="missing")])


def test_other_opening_under_head_and_shifted_axis():
    data = case()
    holes = data["parts"][-1]["features"][0]["positions"]
    x, y = holes[0]
    holes.append([x+8, y])
    assert "head_support" in plan(**data)["candidates"][CODE]["holds"]
    holes.pop()
    holes[0] = [x+.1, y]
    with pytest.raises(ValueError, match="hole count"):
        plan(**data)


def test_bound_sample_cannot_be_silently_lost():
    raw = case()
    source = dict(file="trial.step", sha256="a"*64)
    raw["reviews"] = {CODE: dict(basis="reference", source=source)}
    request = SocketGroup.model_validate(raw)
    lib = Library.default()
    with pytest.raises(ValueError, match="missing or unexpected"):
        plan_socket_group(request, lib, {})
    mismatch = plan_socket_group(request, lib, {CODE: dict(trial_geometry_ok=False)})
    assert "sample_mismatch" in mismatch["candidates"][CODE]["holds"]
    assert not mismatch["trial_steps"]
    match = plan_socket_group(request, lib, {CODE: dict(trial_geometry_ok=True)})
    assert match["trial_steps"][4]["socket_sources"] == {CODE: source}


def test_review_requires_evidence_and_obeys_order():
    lib = Library.default()
    alt = "SHCS-alt"
    lib.items[alt] = dict(lib.items[CODE], code=alt)
    good = dict(basis="sample", safety="pass", residual_risk=1, manufacturing_difficulty=3,
                installation_difficulty=3, lot_extra_minor=5, pack=dict(quantity=6, price_minor=100, basis="quote"))
    reviews = {CODE: good}
    assert not plan(lib, reviews=reviews)["selection_review"]["preferred"]
    reviews[alt] = dict(good, residual_risk=2, pack=dict(quantity=10, price_minor=1, basis="sample"))
    r = plan(lib, reviews=reviews)
    assert r["candidates"][CODE]["total_cost_minor"] == 205
    assert r["selection_review"]["preferred"] == [CODE]
    reviews[alt]["residual_risk"] = 1
    assert plan(lib, reviews=reviews)["selection_review"]["preferred"] == [alt]
    reviews[alt]["lot_extra_minor"] = None
    assert not plan(lib, reviews=reviews)["selection_review"]["preferred"]
    reviews[CODE] = dict(good, safety="fail")
    assert not plan(lib, reviews=reviews)["trial_steps"]


def test_step_round_trip_through_mcp(svc):
    pytest.importorskip("OCP")
    out = asyncio.run(server.init(svc).call_tool("cad_plan_socket_group", dict(request=case(), export_step=True)))
    trial = out.structured_content["trial_step"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert (trial["solid_count"], trial["pair_count"]) == (10, 45)
    assert len(trial["unresolved_thread_overlaps"]) == 4 and not trial["thread_verified"]
    for pair in trial["unresolved_thread_overlaps"]:
        assert pair["overlap_mm3"] == pytest.approx(pair["expected_mm3"])
