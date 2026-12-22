"""Explain a model conflict using the actual rail profile and mounting holes."""
import math

from ..ir.assembly_resolve import translate
from ..rail_overlap import strip_extrema
from .guide_correction import correction_window
from .guide_travel import _cover
from .step_pair import _boolean_overlap, _bounds, _common, _mounted

EPS = 1e-5


def _cut(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer

    op = BRepAlgoAPI_Cut(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid rail profile subtraction")
    return op.Shape()


def _same(a, b):
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    for left, right in ((a, b), (b, a)):
        if TopExp_Explorer(_cut(left, right), TopAbs_SOLID).More():
            raise ValueError("unexplained material in overlap strip")


def _box(lo, hi):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    if any(b-a <= EPS for a, b in zip(lo, hi)):
        raise ValueError("degenerate rail strip")
    return BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape()


def _rail_data(rail):
    from ..traverse_trial import _walls
    from .locator_walls import _items
    from OCP.TopAbs import TopAbs_SOLID

    lo, hi = _bounds(rail)
    prism, level = _cover(rail, lo, hi)
    if prism is None:
        raise ValueError("rail not bounded by a section")
    # The covering prism projects 1 mm beyond both ends. Discard only the
    # outside caps. A void reaching an end must not disappear with a cap.
    voids = []
    for part in _items(_cut(prism, rail), TopAbs_SOLID, "Solid"):
        a, b = _bounds(part)
        if b[2] > lo[2]+EPS and a[2] < hi[2]-EPS:
            voids.append((a, b))
    if not 1 <= len(voids) <= 128:
        raise ValueError("expected a bounded set of internal rail openings")
    left = min(a[0] for a, _ in voids)-.001
    right = max(b[0] for _, b in voids)+.001
    band = _box((left, lo[1]-1, lo[2]-1), (right, hi[1]+1, hi[2]+1))
    return prism, level, band, _walls(rail, 1), lo[2], hi[2]


def _disks(walls, a, b, start, end):
    from OCP.BRep import BRep_Builder
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.TopoDS import TopoDS_Compound
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    # Model only full circular walls spanning the entire depth of the strip.
    holes = sorted((z, d/2, x) for x, z, d, lo, hi in walls
                   if lo <= a[1]+EPS and hi >= b[1]-EPS)
    if not 1 <= len(holes) <= 128 or any(c+r >= d-s for (c, r, _), (d, s, _) in zip(holes, holes[1:])):
        raise ValueError("missing or axially overlapping bores in strip")
    disks = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(disks)
    for z, r, x in holes:
        if not (a[0] < x-r < x+r < b[0] and start < z-r < z+r < end):
            raise ValueError("bore not fully inside strip")
        axis = gp_Ax2(gp_Pnt(x, a[1], z), gp_Dir(0, 1, 0))
        builder.Add(disks, BRepPrimAPI_MakeCylinder(axis, r, b[1]-a[1]).Shape())
    return disks, holes


def _explain(block, rail, data, travel, reference):
    prism, level, band, walls, start, end = data
    lo, hi = _bounds(block)
    if lo[2]+travel[0] < start+EPS or hi[2]+travel[1] > end-EPS:
        raise ValueError("travel reaches rail end")
    volume, overlap = _boolean_overlap(block, prism)
    area_volume, strip = _boolean_overlap(overlap, band)
    if area_volume <= EPS or area_volume > volume+EPS:
        raise ValueError("missing overlap across the hole row")
    a, b = _bounds(strip)
    _same(strip, _box(a, b))
    # Outside the band all rail material equals the constant section. Inside
    # the block's overlap strip, prove *every* missing piece is accounted for.
    row = _box((*a[:2], start), (*b[:2], end))
    disks, holes = _disks(walls, a, b, start, end)
    _same(_cut(row, rail), disks)
    span, thickness = [a[2], b[2]], b[1]-a[1]
    extrema = strip_extrema(span, travel, [(z, r) for z, r, _ in holes], thickness, volume)
    checks = []
    # Also recheck the first tied peak, bounding the number of solid operations
    # even if the maximum is a long plateau across many hole events.
    targets = {r["travel_mm"]: r["overlap_mm3"] for r in
               (extrema["minimum"], extrema["maximum"], extrema["reference"], *extrema["endpoints"])}
    targets.setdefault(extrema["peak_candidates_mm"][0], extrema["maximum"]["overlap_mm3"])
    for q, expected in sorted(targets.items()):
        measured = reference if not q else _common(_mounted(block, translate(0., 0., q)[:3]), rail)
        if not math.isclose(measured, expected, abs_tol=1e-5, rel_tol=1e-6):
            raise ValueError("solid overlap disagrees with strip prediction")
        checks.append(dict(travel_mm=q, measured_mm3=measured, predicted_mm3=expected))
    return dict(status="profile_and_bores", section_z_mm=level, unperforated_overlap_mm3=volume,
                strip_bounds_mm=[a, b], strip_thickness_mm=thickness, holes_z_radius_x_mm=holes,
                extrema=extrema, solid_checks=checks)


def _profile_report(travel):
    return dict(travel_mm=travel, production_release=False, physical_fit_verified=False, motion_authorized=False)


def overlap_profile(block, rail, travel, reference, *, data=None):
    report = _profile_report(travel)
    try:
        if data is None:
            data = _rail_data(rail)
        report.update(_explain(block, rail, data, travel, reference))
    except (ValueError, RuntimeError) as exc:
        report.update(status="inconclusive", reason=str(exc))
    return report


def explain_rail_pairs(blocks, rail, pairs, travel, window):
    """A diagnostic only. Never clear an observed intersection on this basis."""
    try:
        data = _rail_data(rail)
    except (ValueError, RuntimeError) as exc:
        data, reason = None, str(exc)
    for block, pair in zip(blocks, pairs, strict=True):
        if not pair["rail_overlap_mm3"]:
            continue
        if data is None:
            report = dict(_profile_report(travel), status="inconclusive", reason=reason)
        else:
            report = overlap_profile(block, rail, travel, pair["rail_overlap_mm3"], data=data)
        pair["profile"] = report
        try:
            report["registration"] = correction_window(block, rail, *travel, window)
        except (ValueError, RuntimeError) as exc:
            report["registration"] = dict(status="inconclusive", reason=str(exc))
