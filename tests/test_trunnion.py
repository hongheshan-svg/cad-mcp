"""Interior pitch collisions and a single common set of pilots throughout travel."""
from hashlib import sha256
import math

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.trunnion import check, summary
from cadmcp.policy import Policy
from cadmcp.trunnion import SlotBolt, bolt_windows, bound_turn


def bolt(**changes):
    return SlotBolt(**(dict(basis="trial", diameter_mm=10, length_mm=35, stack_mm=2,
                            axial_pm_mm=.25, incomplete_mm=2, engagement_mm=9, floor_mm=1,
                            radial_loss_mm=.15, radial_gap_mm=.1, minimum_spacing_mm=21,
                            per_slot=1) | changes))


def slots():
    angles = list(range(0, 360, 45))
    return dict(pitch_radius_mm=40., slot_width_mm=11., pilot_mm=8.5, holes_deg=angles,
                slots_deg=[[45., 135.], [225., 315.]], spans_mm=[[-75., -55.], [55., 75.]],
                holes=[dict(side=d, angle_deg=a, mouth_x_mm=54*d, straight_lower_mm=14.)
                       for d in (-1, 1) for a in angles])


def test_shared_pilots_both_sides():
    obs = slots()
    out = bolt_windows(obs, bolt(), (-45, 45))
    assert out["common_pattern_deg"] == [[90], [270]]
    assert out["pilots"][0]["engagement_mm"] == 9.75
    assert out["pilots"][0]["floor_mm"] == 1.75
    assert out["slot_end_allowance_deg"] == pytest.approx(math.degrees(2*math.asin(.25/80)))
    assert not out["thread_verified"] and not out["strength_verified"]
    obs["holes"][2]["straight_lower_mm"] = 11.
    assert bolt_windows(obs, bolt(), (-45, 45))["issues"]


@pytest.mark.parametrize("changes", [dict(length_mm=37), dict(length_mm=33), dict(per_slot=2),
                                     dict(radial_loss_mm=.41), dict(diameter_mm=8.5)])
def test_infeasible_patterns(changes):
    assert bolt_windows(slots(), bolt(**changes), (-45, 45))["issues"]


def test_no_overlap_or_reindexing_at_adjacent_sectors():
    with pytest.raises(ValueError):
        bolt(minimum_spacing_mm=9)
    assert bolt_windows(slots(), bolt(minimum_spacing_mm=81), (-45, 45))["issues"]
    assert bolt_windows(slots(), bolt(), (-45.5, 45.5))["issues"]
    assert not bolt_windows(slots(), bolt(per_slot=2), (-.1, .1))["issues"]


def test_collision_between_clear_endpoints():
    seen = {}

    def sample(t):
        seen[t] = max(0., 200*abs(math.sin(math.radians(t+30)/2))-4.)
        return seen[t]

    out = bound_turn((-45., 45.), 100., .02, .1, lambda a, b: 0., sample)
    assert seen[0.] > 0 and seen[-45.] > 0 and seen[-30.] == 0
    assert -27.7 < out["prefix_deg"][0] < -27.5
    assert out["prefix_deg"][1] == 45.


def test_missing_proof_never_counts_as_motion():
    assert bound_turn((-4, 4), 10, .1, .1, lambda a, b: 0., lambda t: None) == dict(
        prefix_deg=[0., 0.], stop=["budget", "budget"])
    assert bound_turn((-4, 4), 10, .1, .1, lambda a, b: 0., lambda t: .10001)["stop"] == [
        "resolution", "resolution"]
    assert bound_turn((-4, 4), 10, .1, .1, lambda a, b: 1., lambda t: None)["stop"] == [None, None]


def test_summary_preserves_blockers_and_largest_overlap():
    result = dict(issues=["budget"], motion_authorized=False, pairs=[{}], slots=slots(), bolts={},
                  witnesses=[dict(overlap_mm3=i, gap_mm=0) for i in range(7)])
    short = summary(result)
    assert short["witness_count"] == 7 and short["witnesses"][0]["overlap_mm3"] == 6
    assert "pairs" not in short and short["issues"] == ["budget"] and not short["motion_authorized"]


def test_digest_and_duplicate_keys(tmp_path):
    policy = Policy(tmp_path/"work", tmp_path/"hold", read_allow=[tmp_path])
    path = tmp_path/"request.json"
    path.write_bytes(b'{"budget":30,"budget":31}')
    with pytest.raises(CadError):
        check(policy, str(path), "0"*64, False)
    with pytest.raises(CadError, match="duplicate"):
        check(policy, str(path), sha256(path.read_bytes()).hexdigest(), False)
