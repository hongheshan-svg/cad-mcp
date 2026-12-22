import asyncio
import base64
import gzip
import hashlib
from copy import deepcopy

import pytest

from cadmcp.ir.assembly_resolve import identity
from cadmcp.pusher_changeover import PusherChangeover, SqueezeDuty, setting, squeeze_bounds
from test_guide_travel import box


def duty():
    def curve():
        return dict(basis="monotone test", samples=[
            dict(force_N=k, low_mm=k/10, high_mm=k/10) for k in (0, 5, 25)])
    return dict(basis="trial", front=curve(), rear=curve(), reaction_min_N=3, reaction_max_N=9,
                resistance_max_N=1, front_cap_N=22)


def test_two_unequal_pads_extreme_resistance_and_jam():
    d = duty()
    d.update(front_cap_N=8)
    for s in d["rear"]["samples"]:
        s["high_mm"] *= 2
    r = squeeze_bounds(SqueezeDuty(**d))
    assert r["need_mm"] == pytest.approx(1.)
    assert r["limits_mm"] == pytest.approx({"front_force": 1.5})
    assert r["jam_mm"] == pytest.approx(.8)
    assert squeeze_bounds(SqueezeDuty(**dict(d, front_cap_N=3))) is None
    with pytest.raises(ValueError):
        SqueezeDuty(**dict(d, front_cap_N=26))
    d["rear"]["samples"][1]["low_mm"] = 2.
    with pytest.raises(ValueError):
        SqueezeDuty(**d)


def test_setting_cannot_round_outside_discrete_range():
    assert setting({"x": 3.1}, {"y": 3.19}, .2)["status"] == "no_setting"
    assert setting({"x": 3.1}, {"y": 3.2}, .2)["trial_mm"] == 3.2


@pytest.fixture
def case(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.policy import Policy

    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))

    def part(name, x, length, y=0.):
        step = tmp_path/(name+".step")
        native = tmp_path/(name+".SLDPRT")
        native.write_bytes(name.encode())
        step.write_bytes(_roundtrip({name: box(x, y, 0, length, 2, 2)})[1])
        return dict(source=dict(native=str(native), native_sha256=hashlib.sha256(native.read_bytes()).hexdigest(),
                                configuration="test", step=str(step), sha256=hashlib.sha256(step.read_bytes()).hexdigest()),
                    pose_mm=identity())

    q = dict(basis="test", toward="+X", moving={"pad": part("pad", -3, 5)}, front="pad",
             fixed={"stop": part("stop", 11, 4)}, rear="stop", stroke_mm=8, probe_mm=.01,
             axial_budget_mm=.02, clearance_mm=.1, increment_mm=.1, export_contact=True, variants={})
    for name, x in [("wide", 6.), ("narrow", 7.)]:
        q["variants"][name] = dict(basis=name, parts={"body": part(name, x, 10-x)},
                                   front_target="body", rear_target="body", duty=duty())

    def run():
        return asyncio.run(server.mcp.call_tool("cad_plan_pusher_changeover", dict(request=q))).structured_content
    return q, run, part


def test_distinct_variants_do_not_share_a_setting(case):
    q, run, _ = case
    out = run()
    assert out["ok"], out
    assert not out["motion_authorized"] and not out["seal_verified"] and not out["production_release"]
    assert out["shared"]["status"] == "disjoint"
    for variant, stroke in (("wide", 5.), ("narrow", 6.)):
        row = out["variants"][variant]
        assert row["double_contact_mm"] == pytest.approx([stroke-.02, stroke+.02], abs=1e-5)
        assert row["window"]["trial_mm"] == pytest.approx(stroke+1)
        scene = row["approach_step"]
        plan = row["native_trial"]
        assert not plan["native_verified"]
        assembly, drawing = [s["spec"] for s in plan["steps"]]
        assert assembly["name"] == drawing["model"] and drawing["title_block"]["designer"] == "AI"
        placed = {plan["members"][c["id"]]["member"]: c for c in assembly["components"]}
        for key, offset in (("body", scene["product_offset_mm"]), ("pad", scene["stroke_mm"]), ("stop", 0.)):
            item = placed[key]
            assert item["expected_native"]["configuration"] == "test"
            assert item["place"]["offset"] == pytest.approx([offset, 0., 0.])
        assert hashlib.sha256(gzip.decompress(base64.b64decode(scene["step_gzip_base64"]))).hexdigest() == scene["sha256"]
        assert min(scene["gaps_mm"].values()) > .009
    del q["variants"]["narrow"]
    assert run()["shared"]["trial_mm"] == pytest.approx(6.)


def test_no_force_claim_from_geometry_and_no_reuse_after_swap(case, tmp_path):
    q, run, _ = case
    del q["variants"]["wide"]["duty"]
    result = run()
    assert result["shared"]["missing"] == ["wide/duty"]
    assert not result["shared"]["trial_mm"]
    assert "approach_step" in result["variants"]["wide"]
    (tmp_path/"wide.step").write_bytes((tmp_path/"narrow.step").read_bytes())
    assert not run()["ok"]


def test_jam_limits_can_exclude_all_even_if_normal_compression_fits(case):
    q, run, _ = case
    for v in q["variants"].values():
        v["duty"]["front_cap_N"] = 12
    result = run()
    assert result["shared"]["status"] == "disjoint"
    row = result["variants"]["wide"]["window"]
    assert row["upper_mm"] == row["upper_bounds_mm"]["jam"] < row["lower_mm"]


def test_early_housing_hit_or_blocked_slide_prevents_trial(case):
    q, run, part = case
    q["fixed"]["pin"] = part("pin", 4, .2)
    result = run()
    assert result["shared"]["status"] == "hold"
    assert "insufficient_approach" in result["variants"]["wide"]["issues"]
    q["fixed"]["pin"] = part("pin", 10.5, .2)
    assert "slide_unconfirmed" in run()["variants"]["wide"]["issues"]


def test_stuck_and_sliding_product_can_give_opposite_answers_at_full_stroke(case):
    q, run, part = case
    # A thin shoulder starts 7.5 mm before the wide product.
    q["moving"]["collar"] = part("collar", -1.7, .2, y=1.9)
    q["moving"]["collar"]["pose_mm"][1][3] = .05
    out = run()
    row = out["variants"]["wide"]
    hit, = [p for p in row["paths"] if "at_limit" in p]
    assert hit["at_limit"]["stuck"]["overlap_mm3"] > 0
    assert hit["at_limit"]["follow"]["gap_mm"] == pytest.approx(.5, abs=2e-5)
    assert hit["at_limit"]["follow"]["near_stroke_mm"] == pytest.approx(8.5, abs=2e-5)
    assert row["path_bound_mm"] < 7.5


def test_trial_identity_uses_placements_and_sources_not_step_header(case):
    from cadmcp.pusher_changeover import contact_specs

    q, _, _ = case
    trial = PusherChangeover(**q)
    scene = dict(product_offset_mm=.5, stroke_mm=5., sha256="a"*64)
    a = contact_specs(trial, "wide", scene)
    assert a == contact_specs(trial, "wide", dict(scene, sha256="b"*64))
    b = contact_specs(trial, "wide", dict(scene, stroke_mm=5.1))
    assert a["steps"][0]["spec"]["name"] != b["steps"][0]["spec"]["name"]
    trial.fixed["stop"].source.native = trial.moving["pad"].source.native
    assert contact_specs(trial, "wide", scene)["status"] == "ambiguous_workspace_file"


def test_duplicate_or_unknown_targets_rejected(case):
    q, _, _ = case
    v = q["variants"]["wide"]
    v["supports"] = [("body", "stop")]
    with pytest.raises(ValueError):
        PusherChangeover(**q)
    v["supports"] = []
    v["parts"]["pad"] = deepcopy(v["parts"]["body"])
    with pytest.raises(ValueError):
        PusherChangeover(**q)
