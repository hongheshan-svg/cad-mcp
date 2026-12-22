"""Independent examples for clipped plate cuts and conservative fallback."""
from math import pi

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.layered_mass import rounded_notch_overtravel, symmetric_pocket_volume
from cadmcp.ir.resolve import resolve_part


def _reliefs():
    return [dict(feature="pocket", name=name+face, face=face, depth=d,
                 profile=dict(shape="rect", width=w, height=h, center=center))
            for name, d, w, h, center in [("Right", 2, 12, 24, (11, 0)), ("Rear", 3, 32, 6, (0, 9))]
            for face in ("top", "bottom")]


def _part(features):
    return resolve_part(PartSpec(name="Layered", part_no="T", title="Trial", material="45#",
                                 base=dict(type="extrude", thickness=14,
                                           profile=dict(shape="rect", width=30, height=20)),
                                 features=features))


def _bore(**fields):
    return dict(dict(feature="hole", name="Bore", face="top", type="simple", size=3, positions=[(9, 0)]),
                **fields)


@pytest.mark.parametrize("face,at", [("top", 12), ("bottom", 2), ("top", None)])
def test_union_of_open_reliefs_and_independent_through_bores(face, at):
    side = _bore(name="Side", face="back", positions=[(-5, 7)], type="counterbore", size=4,
                 counterbore=dict(diameter=6, depth=3))
    part = _part([*reversed(_reliefs()), side, _bore(face=face, at=at)])
    blank = 30*20*14 - 10*20*4 - 30*4*6 + 10*4*4
    bores = pi/4*(3**2*10 + 6**2*3 + 4**2*17)
    assert part.volume_mm3 == pytest.approx(blank-bores, abs=1e-9)


@pytest.mark.parametrize("bore", [
    _bore(positions=[(5, 0)]),  # partial disk at a step
    _bore(positions=[(14, 0)]),  # partial disk at the outside edge
    _bore(positions=[(9, 0), (10, 0)]),
    _bore(at=11),  # starts inside the retained material
    _bore(face="front", positions=[(9, 3)]),  # side bore breaks into a relief
    _bore(type="counterbore", size=3, counterbore=dict(diameter=5, depth=2)),
    _bore(depth=5),
    _bore(type="slot", slot_length=3),
])
def test_unproven_cuts_do_not_trigger_correction(bore):
    part = _part([*_reliefs(), bore])
    assert symmetric_pocket_volume(part.profile, part.bbox, part.holes, part.pockets) is None


def test_unpaired_depth_keeps_old_estimate():
    cuts = _reliefs()
    cuts[0]["depth"] = 1
    part = _part(cuts)
    assert symmetric_pocket_volume(part.profile, part.bbox, part.holes, part.pockets) is None
    assert part.volume_mm3 == 30*20*14 - 12*24*3 - 32*6*6


def test_self_crossing_outline_is_not_a_stock_layer():
    part = _part(_reliefs())
    part.profile.shape = "polygon"
    part.profile.outline = [(-15, -10), (15, 10), (15, -10), (-8, 10)]
    assert symmetric_pocket_volume(part.profile, part.bbox, part.holes, part.pockets) is None


def _notch(width, height, center, radius=2, **fields):
    return dict(dict(feature="pocket", name="Relief", face="top", depth="through",
                     profile=dict(shape="rect", width=width, height=height, center=center, corner_radius=radius)),
                **fields)


@pytest.mark.parametrize("overrun", [3., 3.5, 8.])
def test_open_relief_removes_only_two_inside_arcs(overrun):
    part = resolve_part(PartSpec(
        name="Relieved", part_no="Trial", title="Study", material="Q235", material_density_kg_m3=7850,
        base=dict(type="extrude", thickness=9, profile=dict(shape="rect", width=84, height=26)),
        features=[
            _bore(type="counterbore", size="M4", positions=[(-24, 2.5), (24, 2.5)],
                  counterbore=dict(diameter=8, depth=4.4)),
            _notch(24, 4.6+overrun, (0, -13+(4.6-overrun)/2), radius=3),
            dict(feature="chamfer", name="Corners", edges="outer_vertical", size=.5),
        ]))
    # Straight entry band, then an 18 mm web between two quarter circles.
    area = 24*1.6 + 18*3 + pi*3**2/2
    holes = 2*pi/4*(8**2*4.4 + 4.5**2*4.6)
    expected = (84*26 - area - 4*.5**2/2)*9 - holes
    assert expected == pytest.approx(18104.009574063224, abs=1e-9)
    assert part.volume_mm3 == pytest.approx(expected, abs=1e-9)
    assert part.mass_kg == pytest.approx(expected*7850/1e9, abs=1e-12)


@pytest.mark.parametrize("face", ["top", "bottom"])
@pytest.mark.parametrize("width,height,center", [
    (9, 7, (1, -9.5)), (9, 7, (1, 9.5)), (7, 9, (-14.5, 1)), (7, 9, (14.5, 1)),
])
def test_four_possible_open_edges_and_back_drilling(face, width, height, center):
    part = _part([_notch(width, height, center, face=face), _bore(face="bottom", positions=[(0, 0)])])
    assert part.volume_mm3 == pytest.approx((30*20 - (9*4 - 8 + 2*pi) - pi*1.5**2)*14, abs=1e-9)


@pytest.mark.parametrize("features", [
    [_notch(9, 7, (0, -4))],  # closed slot
    [_notch(9, 7, (0, -8))],  # stock cuts through the outer pair of arcs
    [_notch(9, 7, (0, -12))],  # stock cuts through the inner pair of arcs
    [_notch(9, 7, (0, -14))],  # entirely outside
    [_notch(9, 7, (13, -9.5))],  # corner breakout
    [_notch(9, 25, (0, 0))],  # two opposite open ends
    [_notch(9, 7, (0, -9.5), depth=3)],
    [_notch(9, 7, (0, -9.5)), _bore(face="bottom", positions=[(0, -5)])],
    [_notch(9, 7, (0, -9.5)), _bore(face="left", positions=[(0, 7)])],
    [_notch(9, 7, (0, -9.5)), _bore(positions=[(0, 0), (1, 1)])],
    [_notch(9, 7, (10, -9.5)), dict(feature="chamfer", name="Corners", edges="outer_vertical", size=1)],
])
def test_rounded_notch_does_not_assume_an_unproven_breakout(features):
    part = _part(features)
    assert rounded_notch_overtravel(part.profile, part.pockets[0], part.holes, part.finishes) is None
