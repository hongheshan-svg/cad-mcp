import math

import pytest

from cadmcp.hollow_insert import hollow_solid
from cadmcp.tip_approach import TipApproach, _first, review_tip


def approach(bands, side="high_x", travel=4):
    return TipApproach(entry=side, initial_gap_mm=1, free_slide_mm=.5, relative_travel_mm=[0, travel],
                       tip=dict(basis="tip test", bands=[
                           dict(x_min_mm=a, x_max_mm=b, radius_at_min_mm=u, radius_at_max_mm=v)
                           for a, b, u, v in bands]))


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
