from types import SimpleNamespace

import pytest

from cadmcp.handoff_tools import MountTrial, _withdrawals
from cadmcp.learn.group_withdrawal import GroupWithdrawal

pytest.importorskip("OCP")
from test_fixed_handoff import box


def test_end_and_mid_segment_blockage_and_existing_overlap_are_distinct():
    items = dict(moving=box(0), stop=box(2), thread=box(-.9))
    inventory = {k: dict(proxy=False) for k in items}
    scene = GroupWithdrawal(items, inventory)
    result = scene.screen(["moving"], (4, 0, 0))
    assert result["status"] == "blocked"
    assert result["end_beyond_boxes"] and result["end_box_projection_gap_mm"] == pytest.approx(1)
    assert result["evidence"][0]["at"] == "sweep"
    end = scene.screen(["moving"], (1.5, 0, 0))
    assert end["evidence"][0]["overlap_mm3"] == pytest.approx(.5)
    existing = scene.screen(["moving"], (0, 1, 0))
    assert existing["status"] == "unresolved"
    assert existing["evidence"][0]["status"] == "initial_overlap"
    moved = scene.screen(["moving", "thread"], (0, 1, 0))
    assert moved["status"] == "no_nominal_overlap" and moved["pairs_screened"] == 2
    assert not moved["mounting_route_verified"] and not moved["motion_authorized"]
    with pytest.raises(ValueError, match="moving group"):
        scene.screen(["moving"], (float("nan"), 0, 0))


def test_swept_proxy_cannot_prove_a_clash_or_clearance():
    scene = GroupWithdrawal(dict(a=box(0), b=box(2)), dict(a=dict(proxy=False), b=dict(proxy=True)))
    result = scene.screen(["a"], [4, 0, 0])
    assert result["status"] == "unresolved" and result["evidence"][0]["status"] == "needs_exports"
    assert not result["clearance_verified"]
    reverse = scene.screen(["b"], [-4, 0, 0])
    assert reverse["end_box_projection_gap_mm"] == pytest.approx(1)
    assert not scene.screen(["b"], [-2, 0, 0])["end_beyond_boxes"]


def test_carry_every_body_of_an_instance_and_keep_variants_independent():
    bodies = dict(rod=box(0), seat_a=box(1), seat_b=box(2), base=box(6))
    inventory = {k: dict(proxy=False, index=i) for i, k in enumerate(bodies)}
    outside = [(dict(path=p), None) for p in ("cylinder", "seat", "seat", "support")]
    choices = dict(alone=MountTrial(basis="test", offsets_mm=[[1, 0, 0]]),
                   together=MountTrial(basis="test", offsets_mm=[[1, 0, 0], [3, 0, 0]], carry_paths=["seat"]))
    variants = _withdrawals(choices, bodies, inventory, outside, ["rod"])
    assert variants["alone"]["legs"][0]["status"] == "blocked"
    assert variants["together"]["members"] == ["rod", "seat_a", "seat_b"]
    assert all(r["status"] == "no_nominal_overlap" for r in variants["together"]["legs"])
    choices["unknown"] = SimpleNamespace(carry_paths=["unlisted"])
    with pytest.raises(ValueError, match="additional surrounding"):
        _withdrawals(choices, bodies, inventory, outside, ["rod"])


@pytest.mark.parametrize("vectors", [[[0, 0, 0]], [[0, 0, 1], [0, 0, 1]]])
def test_invalid_trial_vectors(vectors):
    with pytest.raises(ValueError, match="nonzero"):
        MountTrial(basis="test", offsets_mm=vectors)
