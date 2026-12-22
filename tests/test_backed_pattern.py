"""Pattern changes are verified on both bodies, including the full radial web."""
import math

import pytest

from cadmcp.learn.backed_joint import measure_stack
from cadmcp.learn.backed_pattern import relocate_pattern
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _read

pytest.importorskip("OCP")
from test_backed_joint import AXES, _cut, _parts


@pytest.fixture(scope="module")
def stock():
    clamped, tapped, rear = _parts()
    return clamped, tapped, rear, measure_stack(clamped, tapped, rear, AXES, 5, 6)


def test_overlapping_previous_pattern_reopens_and_reverses_without_material_error(stock):
    a, b, rear, sites = stock
    targets = [(13, 3), (-13, -3)]
    upper, lower, proof = relocate_pattern(a, b, sites, 5, targets, 2, 6)
    assert proof["passed"] and proof["new_manufacture_only"] and not proof["baseline"]
    assert not proof["production_release"] and not proof["thread_verified"]
    assert [s["after_mm"] for s in proof["sites"]] == targets

    def crescent(r):
        # Material gained on one side of a circle translated by sqrt(2).
        d = math.sqrt(2)
        return 2*r*r*math.asin(d/(2*r))+d*math.sqrt(r*r-d*d/4)

    expected = [2*(4*crescent(5.5)+8*crescent(3.3)), 2*8*crescent(2.5)]
    reopened = []
    for body, key, amount in zip((upper, lower), ("clamped", "tapped"), expected, strict=True):
        row = proof[key]
        assert row["added_mm3"] == pytest.approx(amount)
        assert row["removed_mm3"] == pytest.approx(amount)
        assert row["inverse_same_solid"] and row["residual_added_mm3"] == row["residual_removed_mm3"] == 0
        saved = _read(_roundtrip({"New": body})[1])
        assert _difference(body, saved)["same_solid"]
        reopened.append(saved)
    assert len(measure_stack(*reopened, rear, targets, 5, 6)) == 2
    assert measure_stack(a, b, rear, AXES, 5, 6) == sites


def test_baseline_preserves_original_objects_but_still_checks_web(stock):
    a, b, _, sites = stock
    upper, lower, proof = relocate_pattern(a, b, sites, 5, AXES, 7.5, 6)
    assert upper is a and lower is b and proof["baseline"]
    assert proof["clamped"]["added_mm3"] == proof["tapped"]["removed_mm3"] == 0
    with pytest.raises(ValueError, match="radial web"):
        relocate_pattern(a, b, sites, 5, AXES, 7.51, 6)


def test_nearby_buried_void_is_inside_thread_major_web_but_outside_pilot_web(stock):
    a, b, _, sites = stock
    # Nearest radius is 4.8 mm. The pilot requires 4.5, the major diameter requires 5.
    bad = _cut(b, (21.95, 2, -5), .15, 1)
    targets = [(17, 2), AXES[1]]
    with pytest.raises(ValueError, match="radial web"):
        relocate_pattern(a, bad, sites, 5, targets, 2, 6)
    assert relocate_pattern(a, bad, sites, 5, targets, 1.75, 6)[2]["passed"]


def test_head_and_grip_are_screened_at_their_actual_depths(stock):
    a, b, _, sites = stock
    targets = [(16, 2), AXES[1]]
    # Same XY. A pocket at radius 6 only violates the larger counterbore envelope.
    blocked = _cut(a, (22, 2, -19), .25, 1)
    acceptable = _cut(a, (22, 2, -14), .25, 1)
    with pytest.raises(ValueError, match="radial web"):
        relocate_pattern(blocked, b, sites, 5, targets, 2, 6)
    assert relocate_pattern(acceptable, b, sites, 5, targets, 2, 6)[2]["passed"]


def test_inter_hole_web_is_counted_once(stock):
    a, b, _, sites = stock
    assert relocate_pattern(a, b, sites, 5, [(6.5, 0), (-6.5, 0)], 2, 6)[2]["passed"]
    with pytest.raises(ValueError, match="inter-hole"):
        relocate_pattern(a, b, sites, 5, [(6.49, 0), (-6.5, 0)], 2, 6)


def test_stale_measurement_must_not_move_a_different_stack(stock):
    a, b, _, sites = stock
    with pytest.raises(ValueError, match="counterbore"):
        relocate_pattern(a, b, [dict(sites[0], head_bore_mm=10), sites[1]], 5, AXES, 2, 6)
    with pytest.raises(ValueError, match="pilot"):
        relocate_pattern(a, b, sites, 4.9, AXES, 2, 6)
    with pytest.raises(ValueError, match="duplicate"):
        relocate_pattern(a, b, [sites[0], sites[0]], 5, AXES, 2, 6)


def test_inverse_comparison_rejects_an_accidental_remote_edit(stock, monkeypatch):
    from cadmcp.learn import backed_pattern

    a, b, _, sites = stock
    replay = backed_pattern._replay
    calls = []

    def edit(body, tools, *, restore):
        shape = replay(body, tools, restore=restore)
        calls.append(restore)
        # Small enough to pass the volume balance. A solid still remains in the difference.
        if len(calls) == 2:
            return _cut(shape, (0, 10, -12.01), .005, .01)
        return shape

    monkeypatch.setattr(backed_pattern, "_replay", edit)
    with pytest.raises(ValueError, match="unexplained geometry"):
        relocate_pattern(a, b, sites, 5, [(13, 3), (-13, -3)], 2, 6)


@pytest.mark.parametrize("axes", [[], [AXES[0]], [AXES[0]]*2, [(1, 2), (float("nan"), 0)]])
def test_empty_missing_duplicated_or_invalid_positions_are_rejected(stock, axes):
    a, b, _, sites = stock
    with pytest.raises(ValueError):
        relocate_pattern(a, b, sites, 5, axes, 2, 6)
