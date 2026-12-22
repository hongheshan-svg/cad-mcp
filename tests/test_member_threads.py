import math

import pytest

from cadmcp.learn.member_threads import _NOTE, _register, _review


def circle(x, y, diameter, sweep=360):
    return [(x+diameter/2*math.cos(math.radians(sweep*i/18)),
             y+diameter/2*math.sin(math.radians(sweep*i/18))) for i in range(19)]


def fixture():
    members, paths = [], []
    for i, (x, y) in enumerate([(0, 0), (24, 0), (0, 47), (9, 1), (13, 14)]):
        diameter = 8.5 if i < 3 else 4.2
        band = dict(side="+y", mouth_mm=[x, 5, y], diameter_mm=diameter)
        members.append(dict(body_index=i+1, side_bands=[band]))
        paths.append(circle(20-x/20, 5+y/20, diameter/20))
        if i >= 3:
            paths.append(circle(20-x/20, 5+y/20, 5/20, 285))
    notes = [dict(count=2, pilot_mm=4.2, nominal_mm=5, leader=dict(tip_mm=[19.655, 5.05]))]
    return members, paths, notes


def test_register_member_threads_independently():
    result = _review(*fixture(), "+y", .05, 8.5, 4.2)
    assert result["landmark_count"] == 3
    assert result["transform"][1] == (-1, 1)
    assert [s["leader_target"] for s in result["sites"]] == [True, False]
    assert not result["thread_confirmed"] and not result["production_release"]


@pytest.mark.parametrize("problem", ["landmark", "duplicate_view", "arc", "tip", "count", "pilot",
                                     "duplicate_note", "duplicate_circle", "side", "scale"])
def test_reject_ambiguous_or_partial_thread_evidence(problem):
    members, paths, notes = fixture()
    if problem == "landmark":
        paths.pop(0)
    elif problem == "duplicate_view":
        paths.extend([[(x+5, y) for x, y in p] for p in paths[:3]])
    elif problem == "arc":
        paths.pop()
    elif problem == "tip":
        notes[0]["leader"]["tip_mm"] = [20.2125, 5]
    elif problem == "count":
        notes[0]["count"] = 1
    elif problem == "pilot":
        notes[0]["pilot_mm"] = 4.1
    elif problem == "duplicate_note":
        notes *= 2
    elif problem == "duplicate_circle":
        paths.append(paths[3])
    elif problem == "side":
        members[4]["side_bands"][0]["side"] = "-y"
    with pytest.raises(ValueError):
        _review(members, paths, notes, "+y", .1 if problem == "scale" else .05, 8.5, 4.2)


def test_symmetric_landmarks_cannot_determine_orientation():
    sites = [(0, 0), (5, 0), (0, 5), (5, 5)]
    with pytest.raises(ValueError, match="ambiguous"):
        _register(sites, sites, 1)


def test_through_annotation_requires_both_through_tokens():
    assert _NOTE.fullmatch("12 x M5 - 6H 贯穿 4.2 贯穿")
    assert not _NOTE.fullmatch("12 x M5 - 6H 贯穿 4.2 深8")
    assert not _NOTE.fullmatch("12 x M5 - 6H 深4 4.2 贯穿")


def test_annular_support_ends_inside_cavity():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.member_threads import thread_support

    solids = [BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, z), 20, 20, h).Solid() for z, h in [(0, 10), (10, 4)]]
    report = thread_support(solids, [0, 0, 0], [0, 0, 1], 15, 8.6, 10, 1)
    assert report["equivalent_mm_by_body"] == pytest.approx([10, 4])
    assert report["tail_mm_by_body"] == pytest.approx([0, 0])
    assert not report["thread_confirmed"]
    with pytest.raises(ValueError):
        thread_support(solids, [0, 0, 0], [0, 0, 1], 15, 10, 10, 1)
