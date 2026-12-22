"""Cross and longitudinal sections must expose clearance below each shoulder."""
import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.section import SectionPlan, floor_witnesses, geometry


def _part(angle=0, pitch=23, *, face="top", head=True):
    features = [dict(feature="hole", type="slot", name="Clearance", face=face,
                     positions=[(-48, 0), (48, 0)], size=8.5, slot_length=pitch, slot_angle=angle)]
    if head:
        features.extend(dict(feature="pocket", name=f"Seat{i}", face=face, depth=9.5,
                             profile=dict(shape="slot", width=15.5, length=pitch+15.5,
                                          angle=angle, center=(x, 0))) for i, x in enumerate((-48, 48)))
    return resolve_part(PartSpec(name="Plate", part_no="Plate", title="Plate", material="Q235",
                                 base=dict(type="extrude", profile=dict(shape="rect", width=170, height=90),
                                           thickness=17), features=features))


def _extents(poly, axis=0):
    return tuple(fn(q[i] for q in poly) for i in (axis, 2) for fn in (min, max))


@pytest.mark.parametrize("angle,pitch,kind,outer,inner", [(90, 24, "full", 15.5, 8.5), (0, 26, "step", 41.5, 34.5)])
def test_shoulder_does_not_bridge_the_clearance_opening(angle, pitch, kind, outer, inner):
    part = _part(angle, pitch)
    path = [(-85, 85, 0)] if kind == "full" else [(-85, -18, 0), (-18, 18, 9), (18, 85, 0)]
    section = SectionPlan("A", kind, "front", "top", path)
    g = section.geometry = geometry(part, section)
    voids = {_extents(poly) for poly in g["voids"]}
    edges = {_extents([a, b]) for pl in g["edges"] for a, b in zip(pl, pl[1:])}
    assert len(voids) == 4 and len(edges) == 12
    for x in (-48, 48):
        a, b = x-outer/2, x+outer/2
        c, d = x-inner/2, x+inner/2
        assert {(a, b, 7.5, 17), (c, d, 0, 7.5)} <= voids
        assert {(a, c, 7.5, 7.5), (d, b, 7.5, 7.5), (a, a, 7.5, 17), (b, b, 7.5, 17),
                (c, c, 0, 7.5), (d, d, 0, 7.5)} <= edges
    for pocket in part.pockets:
        witness, _ = floor_witnesses(part, pocket, section)
        x = pocket["profile"].data["center"][0]
        assert inner/2 < abs(witness[0]-x) < outer/2


def test_opposite_face_and_left_view_retain_a_real_upper_clearance():
    part = _part(angle=90, face="bottom")
    g = geometry(part, SectionPlan("A", "full", "left", "top", [(-45, 45, -48)]))
    assert {_extents(poly, 1) for poly in g["voids"]} == {(-19.25, 19.25, 0, 9.5), (-15.75, 15.75, 9.5, 17)}


def test_off_axis_section_intersects_caps_or_only_the_head():
    p = _part()
    for offset in (2.5, 4.25, 6, 7.75):
        g = geometry(p, SectionPlan("A", "full", "front", "top", [(-85, 0, offset)]))
        voids = [_extents(poly) for poly in g["voids"]]
        expected = [(r, lo, hi) for r, lo, hi in [(7.75, 7.5, 17), (4.25, 0, 7.5)] if offset < r]
        assert len(voids) == len(expected)
        for bounds, (r, lo, hi) in zip(voids, expected):
            half = 11.5+math.sqrt(r*r-offset*offset)
            assert bounds == pytest.approx((-48-half, -48+half, lo, hi))


def test_oblique_slot_does_not_add_a_wall_at_a_step_turn():
    p = _part(angle=45, head=False)
    g = geometry(p, SectionPlan("A", "step", "front", "top", [(-85, -48, 0), (-48, 0, 1)]))
    assert len(g["edges"]) == 2 and len(g["voids"]) == 2
    low, high = sorted(_extents(e)[0] for e in g["edges"])
    assert (low, high) == pytest.approx((-48-4.25*math.sqrt(2), -47+4.25*math.sqrt(2)))
