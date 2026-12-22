"""Equal speed on two different path segments is not a fixed relative pose."""
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn import bend_spacing
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _common, _mounted
from cadmcp.learn.translation import _gap


def inspect(work, pitches=(10.,), center=(0., 0., 0.), radius=20., clearance=.1):
    return bend_spacing.inspect_bend_spacing(work, center, radius, pitches, clearance)


def actual(work, r, pitch, lead):
    """In the world frame translate the leader and rotate the follower about -Y."""
    angle = (lead-pitch)/r
    c, s = math.cos(angle), math.sin(angle)
    leader = _mounted(work, translate(0, 0, lead)[:3])
    rear = _mounted(work, [[1, 0, 0, 0], [0, c, -s, r*(c-1)], [0, s, c, r*s]])
    return leader, rear


def test_mid_transition_collision_when_arc_and_line_both_clear():
    # The registration point can lie outside an eccentric solid.
    work = _box(-1, 1, -6, -4, -8, -2)
    row, = inspect(work, pitches=[8], radius=10)["trials"]
    assert row["arc"]["gap_lower_mm"] > .1 and row["straight"]["gap_lower_mm"] > .1
    witness = row["witness"]
    assert row["status"] == "blocked" and 0 < witness["lead_mm"] < 8
    assert witness["overlap_mm3"] > 0
    assert _common(*actual(work, 10, 8, witness["lead_mm"])) == pytest.approx(witness["overlap_mm3"])


def test_bend_only_collision_and_positive_gap_below_requirement():
    work = _box(-1, 1, -3, 3, -4, 4)
    trial, = inspect(work, [9])["trials"]
    assert trial["straight"]["gap_lower_mm"] > .9
    assert trial["arc"]["overlap_mm3"] > 0 and trial["status"] == "blocked"
    tight, = inspect(work, [8.05])["trials"]
    assert tight["straight"]["gap_mm"] == pytest.approx(.05)
    assert tight["straight"]["overlap_mm3"] == 0
    assert tight["status"] == "blocked"


def test_invariant_reference_translation_and_lower_bound_at_world_poses():
    work = _box(-1, 1, -2, 1, -4, 3)
    center = (20, -50, -145)
    at = _mounted(work, translate(*center)[:3])
    result = inspect(work, [10, 11])
    shifted = inspect(at, [10, 11], center)
    assert result["status"] == "hold" and not result["preferred"]
    assert not result["motion_authorized"] and not result["production_release"]
    json.dumps(result, allow_nan=False)
    for row, other in zip(result["trials"], shifted["trials"], strict=True):
        assert row["status"] == other["status"] == "clear"
        assert row["gap_lower_mm"] == pytest.approx(other["gap_lower_mm"])
        assert row["gap_lower_mm"] > .1
        pitch = row["pitch_mm"]
        for i in range(11):
            assert row["gap_lower_mm"] <= _gap(*actual(work, 20, pitch, i*pitch/10))


def test_budget_exhaustion_preserves_processed_trials_without_credit_for_the_rest(monkeypatch):
    work = _box(-1, 1, -6, -4, -8, -2)
    monkeypatch.setattr(bend_spacing, "_MAX_EXACT", 0)
    single, = inspect(work, pitches=[8], radius=10)["trials"]
    assert single["status"] == "unresolved" and single["reason"] == "budget"
    monkeypatch.setattr(bend_spacing, "_MAX_PROJECTIONS", 4)
    rows = inspect(_box(-1, 1, -1, 1, -1, 1), [12, 11, 10], radius=10)["trials"]
    assert rows[0]["status"] == "clear"
    assert all(row["status"] == "unresolved" and row["gap_lower_mm"] is None for row in rows[1:])


@pytest.mark.parametrize("change", [dict(center=(0, 0)), dict(center=(0, float("inf"), 0)),
    dict(pitches=[1, 1.]), dict(pitches=[]), dict(pitches=[True]), dict(pitches=[1000]),
    dict(radius=0), dict(clearance=-1)])
def test_invalid_spacing_input(change):
    with pytest.raises(ValueError):
        inspect(_box(0, 1, 0, 1, 0, 1), **change)
