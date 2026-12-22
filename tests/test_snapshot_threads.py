"""Declared pilot interpenetration is a nominal review finding only."""
from collections import Counter
from itertools import combinations
import math

import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.assembly_contacts import _pair
from cadmcp.learn.backed_joint import _gauge
from cadmcp.learn.port_body import _cut
from cadmcp.learn.snapshot_threads import check_threads
from cadmcp.learn.socket_head import socket_head
from cadmcp.learn.step_pair import _mounted

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.gp import gp_Pnt


def _contacts(placed):
    rows = [dict(a=a, b=b, a001=False, **_pair(placed[a], placed[b])) for a, b in combinations(placed, 2)]
    counts = Counter(row["status"] for row in rows)
    return dict(basis="planned_step", total_pairs=len(rows), pairs=rows, counts=dict(counts),
                complete=True, no_overlap_detected=not counts["overlap"], outside_scope=0)


def _bolt():
    return socket_head(10, 16, 16, 10, head_chamfer=.8, tip_chamfer=.5, key_width=8, key_depth=5, key_point=2)


def _plate(*, x=0., diameter=8.5, low=-20., blind=False):
    block = BRepPrimAPI_MakeBox(gp_Pnt(-15, -15, low), 30, 30, -4-low).Shape()
    return _cut(block, _gauge((x, 0.), diameter, low+1 if blind else low-1., -3.))


def _check(placed, pairs=None):
    return check_threads(placed, _contacts(placed), [("bolt", "plate")] if pairs is None else pairs)


@pytest.mark.parametrize("sign", [1, -1])
def test_explicit_nominal_annulus_matches_both_directions_without_waiver(sign):
    frame = matmul(translate(15, 3, 2), rotate_xyz(180 if sign == 1 else 0, 0, 0))
    scene = dict(plate=_mounted(_plate(), frame[:3]), bolt=_mounted(_bolt(), frame[:3]))
    result = _check(scene)
    assert result["status"] == "review_only" and not result["issues"]
    assert not any(result[k] for k in ("production_release", "assembly_authorized", "thread_verified",
                                       "clearance_verified"))
    row, = result["verified_pairs"]
    assert row["same_solid"] and row["direction_z"] == sign
    assert row["axis_mm"] == pytest.approx((15, 3)) and row["insertion_mm"] == pytest.approx(12.)
    assert row["pilot_mm"] == 8.5 and row["shank_mm"] == 10.
    assert row["overlap_mm3"] == pytest.approx(math.pi*((25-4.25**2)*12-.5**2*(5-.5/3)))


def test_unmatched_duplicate_and_unreported_overlaps_block():
    group = dict(plate=_plate(), bolt=_bolt(), other=_gauge((50, 0), 8, 0, 4))
    contacts = _contacts(group)
    pair = ("bolt", "plate")
    for pairs in ([], [pair, pair], [pair, ("bolt", "other")], [pair, ("other", "plate")],
                  [pair, ("missing", "plate")], [("plate", "bolt")]):
        assert check_threads(group, contacts, pairs)["status"] == "blocked"
    group["other"] = _gauge((10, 0), 2, -8, -3)
    assert _check(group)["status"] == "blocked"
    assert check_threads(group, contacts, [pair])["status"] == "blocked"


def test_clean_non_threaded_assembly_requires_complete_evidence():
    group = dict(a=_gauge((0, 0), 4, 0, 4), b=_gauge((10, 0), 4, 0, 4))
    contacts = dict(basis="planned_step", total_pairs=1, counts=dict(box_separated=1),
                    outside_scope=0, pairs=[], complete=True, no_overlap_detected=True)
    assert check_threads(group, contacts, [])["status"] == "review_only"
    for changes in [dict(complete=False), dict(outside_scope=1), dict(counts={}), dict(total_pairs=0)]:
        assert check_threads(group, dict(contacts, **changes), [])["status"] == "blocked"
    group["b"] = _gauge((0, 0), 4, 3, 7)
    assert check_threads(group, contacts, [])["status"] == "blocked"


@pytest.mark.parametrize("changes", [dict(x=.02), dict(diameter=8.4), dict(blind=True), dict(low=-15.)])
def test_axis_diameter_straight_through_and_end_limits(changes):
    assert _check(dict(bolt=_bolt(), plate=_plate(**changes)))["status"] == "blocked"


def test_full_pilot_wall_alone_cannot_prove_a_complete_annulus():
    # The extra opening only cuts the annulus, leaving the circular mouth
    # and the entire nominal pilot wall intact.
    plate = _cut(_plate(), _gauge((4.65, 0), .2, -21., -3.))
    result = _check(dict(bolt=_bolt(), plate=plate))
    assert result["status"] == "blocked" and "annulus" in str(result["issues"])


def test_two_opposing_screws_cannot_claim_a_single_pilot():
    frame = matmul(translate(0, 0, -40), rotate_xyz(180, 0, 0))
    group = dict(plate=_plate(low=-36.), bolt=_bolt(), opposite=_mounted(_bolt(), frame[:3]))
    result = _check(group, [("bolt", "plate"), ("opposite", "plate")])
    assert result["status"] == "blocked" and "same pilot" in str(result["issues"])


def test_smooth_rod_and_changed_or_absent_evidence_do_not_qualify():
    group = dict(plate=_plate(), bolt=_gauge((0, 0), 10., -16., 0.))
    assert _check(group)["status"] == "blocked"
    group["bolt"] = _bolt()
    contacts = _contacts(group)
    row, = contacts["pairs"]
    for altered in (dict(overlap_mm3=row["overlap_mm3"]+.1), dict(overlap_bounds_mm=[[0.]*3]*2),
                    dict(status="unresolved"), dict(overlap_bounds_mm=[[float("nan")]*3]*2)):
        report = dict(contacts, pairs=[dict(row, **altered)])
        assert check_threads(group, report, [("bolt", "plate")])["status"] == "blocked"
