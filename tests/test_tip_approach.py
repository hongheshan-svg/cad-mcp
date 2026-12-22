import math

import pytest

from cadmcp.approach_sheet import approach_sheet
from cadmcp.hollow_insert import hollow_solid
from cadmcp.tip_approach import TipApproach, _first, review_tip


def approach(bands, side="high_x", travel=4):
    return TipApproach(entry=side, initial_gap_mm=1, free_slide_mm=.5, relative_travel_mm=[0, travel],
                       tip=dict(basis="tip test", bands=[
                           dict(x_min_mm=a, x_max_mm=b, radius_at_min_mm=u, radius_at_max_mm=v)
                           for a, b, u, v in bands]))


@pytest.mark.parametrize("side", ["high_x", "low_x"])
def test_bore_entry(side):
    pytest.importorskip("OCP")
    bore = [(0, 2), (5, 2), (6, 3)] if side == "high_x" else [(0, 3), (1, 2), (6, 2)]
    profiles = dict(outer=[(0, 4), (6, 4)], bore=bore, volume_mm3=math.pi*(96-20-19/3))
    solid = hollow_solid(profiles)
    req = approach([(0, 4, 1.5, 3.5)], side)
    result = review_tip(req, profiles, solid)
    hit = result["first_contact"]
    assert hit["penetration_mm"] == 2 and hit["bore_depth_mm"] == 1
    assert hit["local_x_mm"] == (5 if side == "high_x" else 1)
    assert hit["relative_travel_mm"] == 3 and hit["ideal_travel_after_free_slide_mm"] == 3.5
    initial, contact, late = result["samples"]
    assert initial["rigid_overlap_mm3"] == contact["rigid_overlap_mm3"] == 0
    assert late["rigid_overlap_mm3"] > 0
    assert not result["production_release"] and not result["compression_verified"]
    svg = approach_sheet("A&B", req, profiles, result)
    assert "A&amp;B" in svg and svg.count("<circle") == 2
    req = approach([(0, 4, 1, 1)], side)
    result = review_tip(req, profiles, solid)
    assert result["first_contact"] is None
    assert "<circle" not in approach_sheet("small", req, profiles, result)


@pytest.mark.parametrize("bands,bore,depth", [
    ([(0, 4, 3, 3)], [(0, 3), (5, 2)], 0),
    ([(0, 4, 2.5, 2.5)], [(0, 3), (1, 2)], .5),
    ([(0, 1, 1, 1), (1, 4, 3, 3)], [(0, 2), (6, 2)], 1),
    ([(0, 1, 1, 2.5), (1, 4, 1, 1)], [(0, 3), (2, 2)], 2),
    ([(0, 4, 1, 1.5)], [(0, 2), (10, 1)], None),
])
def test_first_contact_at_boundary_or_shoulder(bands, bore, depth):
    hit = _first(approach(bands).tip.bands, bore)
    assert (hit[0] if hit else None) == depth


@pytest.mark.parametrize("bands", [[(1, 4, 1, 2)], [(0, 1, 1, 1)], [(0, 2, 2, 0), (2, 4, 0, 1)]])
def test_reject_missing_or_disconnected_tip(bands):
    with pytest.raises(ValueError):
        approach(bands)
