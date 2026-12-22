import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part


def _block(*features, dimensions=(58, 41, 13), density=2710, **profile):
    width, height, thickness = dimensions
    return resolve_part(PartSpec(
        name="Block", part_no="Block", title="板", material="AL6061" if density == 2710 else "S45C",
        material_density_kg_m3=density,
        base={"type": "extrude", "thickness": thickness, "profile": {
            "shape": "rect", "width": width, "height": height, **profile,
        }},
        features=list(features),
    ))


def _corners(*points, size=1, name="Corners"):
    return {"feature": "chamfer", "name": name, "edges": "points", "size": size, "points": points}


def _tap(face, size, positions, **args):
    return {"feature": "hole", "name": face.title() + "Taps", "face": face, "type": "tapped",
            "size": size, "positions": positions, **args}


def test_y_edge_cuts_with_through_and_blind_tapped_holes():
    part = _block(
        _tap("front", "M8", [(x, z) for x in (-6, 31) for z in (14, 49)]),
        _tap("left", "M8", [(0, z) for z in (12, 33, 54)], depth=19, thread_depth=15, drill_point_angle=118),
        _corners((52, 0, 0), (52, 0, 66), size=2), dimensions=(104, 21, 66), density=7850,
    )
    tip = 3.4 / math.tan(math.radians(59))
    expected = (104 * 66 - 4) * 21 - math.pi * 3.4**2 * (4 * 21 + 3 * 19 + tip)
    assert part.volume_mm3 == pytest.approx(expected, abs=1e-7)
    assert part.mass_kg * 1000 == pytest.approx(1090.091326, abs=1e-6)


def test_z_edge_cuts_with_side_drill_points():
    part = _block(
        _tap("top", "M6", [(x, y) for x in (-3, 14) for y in (-12.5, 12.5)]),
        _tap("left", "M6", [(-12.5, 6.5), (12.5, 6.5)], depth=16, thread_depth=12, drill_point_angle=118),
        _corners((29, -20.5, 6.5), (29, 20.5, 6.5), size=1.5),
    )
    tip = 2.5 / math.tan(math.radians(59))
    expected = (58 * 41 - 1.5**2) * 13 - math.pi * 2.5**2 * (4 * 13 + 2 * (16 + tip / 3))
    assert part.volume_mm3 == pytest.approx(expected, abs=1e-7)
    assert part.mass_kg * 1000 == pytest.approx(79.174685, abs=1e-6)


def test_distinct_x_edges_of_offset_stock_with_different_sizes():
    part = _block(_corners((7, -24.5, 13), size=0.75),
                  _corners((7, 16.5, 0), size=2.5, name="Opposite"), center=(7, -4))
    assert part.volume_mm3 == 58 * 41 * 13 - 58 * (0.75**2 + 2.5**2) / 2


def test_two_chamfers_share_one_vertex_in_same_operation():
    pair = _corners((29, 0, 0), (29, 20.5, 6.5), size=3)
    assert _block(pair).volume_mm3 == pytest.approx(_block().volume_mm3 - 3**2 * (41+13)/2 + 3**3/3)
    single = _corners((29, 0, 0), size=3)
    second = _corners((29, 20.5, 6.5), size=3, name="Later")
    assert _block(single, second).volume_mm3 == _block().volume_mm3


@pytest.mark.parametrize("points,size", [
    ([(29, 0, 13), (29, 0, 0)], 8),    # opposite cuts meet in thickness
    ([(29, 20.5, 13)], 1.5),           # vertex
    ([(29, 0, 6.5)], 1.5),             # face
    ([(29, 1.5, 0)], 1.5),             # off midpoint
    ([(29, 0, 0)], 13),                # cut consumes a full side
])
def test_ambiguous_cuts_leave_estimate_unchanged(points, size):
    assert _block(_corners(*points, size=size)).volume_mm3 == _block().volume_mm3


def test_repeated_edge_in_two_features_and_rounded_stock_are_not_deducted():
    edge = _corners((29, 20.5, 6.5))
    assert _block(edge, dict(edge, name="Again")).volume_mm3 == _block().volume_mm3
    assert _block(edge, corner_radius=1.5).volume_mm3 == _block(corner_radius=1.5).volume_mm3


@pytest.mark.parametrize("other", [
    {"feature": "hole", "type": "simple", "size": 5, "positions": [(26, 0)]},
    {"feature": "hole", "type": "simple", "size": 3, "positions": [(26, 0)], "chamfer": 1, "face": "bottom"},
    {"feature": "hole", "type": "simple", "size": 3, "positions": [(27.3, 0)], "depth": 11.8,
     "drill_point_angle": 118},
    {"feature": "hole", "type": "slot", "size": 3, "positions": [(24, 0)], "slot_length": 6},
    {"feature": "pocket", "depth": "through", "profile": {"shape": "rect", "width": 4, "height": 4}},
    {"feature": "boss", "height": 5, "profile": {"shape": "rect", "width": 4, "height": 4}},
])
def test_possible_cut_overlap_or_unsupported_geometry_keeps_previous_estimate(other):
    other = dict(other, name="Other")
    cut = _corners((29, 0, 0), size=2)
    assert _block(other, cut).volume_mm3 == _block(other).volume_mm3


def test_mixed_explicit_rounds_and_chamfers_keep_stock_estimate():
    # Existing profile rounding only applies to all-fillet edge groups.
    fillet = dict(_corners((29, 20.5, 6.5), name="Round"), feature="fillet")
    assert _block(fillet, _corners((29, 0, 0))).volume_mm3 == _block().volume_mm3


def test_short_blind_hole_can_share_projection_without_reaching_the_cut():
    hole = {"feature": "hole", "name": "Blind", "type": "simple", "size": 5,
            "positions": [(26, 0)], "depth": 6}
    assert _block(hole, _corners((29, 0, 0), size=2)).volume_mm3 == _block(hole).volume_mm3 - 2**2 * 41 / 2
