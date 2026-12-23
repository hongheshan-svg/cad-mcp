import math
from dataclasses import replace

import pytest

from cadmcp.screw_geometry import ScrewGeometry, measure_screw
from cadmcp.screw_rims import Arc, reconstruct_faces


def arc(z, r, start, span):
    def point(angle):
        return (r*math.cos(angle), r*math.sin(angle), z)

    return Arc((0., 0., z), (0., 0., 1.), r, r*span,
               tuple(point(u) for u in (start, start+span/2, start+span)))


def patches():
    # Synthetic profile with a rounded crown, split cylinders and four sectors per rim.
    rims = [(0., 2.5), (.5, 3.), (4., 3.), (4., 2.), (4.5, 1.5), (13.5, 1.5), (14., 1.)]
    areas = [math.pi*2.5**2, math.pi*(2.5*math.pi/2+.5), 21*math.pi, 5*math.pi,
             math.pi*(math.pi-.5), 27*math.pi, math.pi*2.5*math.sqrt(.5), math.pi]
    result = []
    for i, kind in enumerate(("plane", "torus", "cylinder", "plane", "torus", "cylinder", "cone", "plane")):
        for shift in (0., math.pi):
            arcs = []
            for z, r in rims[max(i-1, 0):i+1]:
                a = arc(z, r, shift+.37, .4)
                b = arc(z, r, shift+.77, math.pi-.4)
                arcs.extend([a, replace(b, samples=b.samples[::-1], normal=(0., 0., -1.))])
            result.append((kind, areas[i]/2, arcs))
    return result


def profile(rows):
    return ScrewGeometry(sha256="1"*64, configuration="A", faces=rows)


def test_split_surfaces_crossing_angle_wrap_and_reversed_edges():
    native = profile(reconstruct_faces(patches()[::-1]))
    report = measure_screw(native)
    assert report["length_mm"] == 10 and report["root_mm"] == 4
    assert report["head_height_mm"] == 4 and report["tip_chamfer_mm"] == .5


@pytest.mark.parametrize("bad", ["duplicate", "gap", "off_axis", "wrong_area", "wrong_round"])
def test_reject_same_total_angle_with_duplicate_and_other_inconsistencies(bad):
    rows = patches()
    if bad == "duplicate":
        rows[1] = rows[0]
    if bad == "gap":
        rows[1][2].pop()
    if bad == "off_axis":
        rows[1][2][0] = replace(rows[1][2][0], normal=(0, 1, 0))
    if bad == "wrong_area":
        rows[2] = ("torus", rows[2][1]-.2, rows[2][2])
    if bad == "wrong_round":
        for _, _, arcs in rows:
            for i, a in enumerate(arcs):
                if a.center[2] == .5:
                    arcs[i] = replace(a, center=(0., 0., .6), samples=tuple((x, y, .6) for x, y, _ in a.samples))
    with pytest.raises(ValueError, match="gap or overlap|tilted|area|rounding"):
        measure_screw(profile(reconstruct_faces(rows)))
