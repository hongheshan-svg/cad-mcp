"""One-sided through counterbores in rectangular stock with optional corner rounds."""
import base64
import hashlib
import math

from ..ir.profile_clearance import plate_clearances
from ..ir.resolve import ResolvedPart
from ..stepped_joint import _rigid_matrix
from .bench_export import _roundtrip
from .channel_export import _solid
from .plate_bore_map import plate_bore_map
from .step_change import _cut_shape, _difference
from .step_pair import _mounted, _read
from .stepped_plate import _blank


def _supported(p):
    return (p.base_type == "extrude" and p.profile is not None and p.profile.shape == "rect"
            and not (p.pockets or p.bosses or p.finishes or p.gear or p.tube_stock or p.cylinder_seat or p.casting)
            and any(h.cbore for h in p.holes) and len({h.face for h in p.holes}) == 1
            and all(h.face in ("top", "bottom") and h.at is None and h.through and h.depth == p.thickness
                    and h.type in ("counterbore", "simple") and bool(h.cbore) == (h.type == "counterbore")
                    and not (h.slot or h.csink or h.drill_point_depth or h.intermediate_recesses)
                    for h in p.holes))


def _build(p):
    from .step_access import _cylinder

    if not _supported(p):
        raise ValueError("expected one-sided through counterbores and optional plain bores in rectangular stock")
    gaps = plate_clearances(p)
    if not 1 <= len(gaps) <= 128 or any(g["wall_mm"] <= 0 for g in gaps):
        raise ValueError("unsupported hole count or opening outside stock")
    t = p.thickness
    radius = p.profile.data["corner_radius"]
    rounds = {point: radius for point in p.profile.outline} if radius else {}
    tools, holes, volumes = [], [], []
    for h in p.holes:
        dia, depth = h.cbore or (h.drill, 0.)
        if h.cbore and not (0 < h.drill < dia and 0 < depth < t):
            raise ValueError("invalid counterbore dimensions")
        for inst in h.instances:
            xy = inst.uv
            if any(math.dist(xy, other) <= (dia+d)/2 for other, d in holes):
                raise ValueError("overlapping counterbore openings")
            holes.append((xy, dia))
            volumes.append(math.pi/4 * (h.drill**2 * (t-depth) + dia**2 * depth))
            tools.append((xy, h.drill, -1., t+1.))
            if h.cbore:
                lo, hi = (t-depth, t+1.) if h.face == "top" else (-1., depth)
                tools.append((xy, dia, lo, hi))
    if not math.isclose(p.profile.area*t-math.fsum(volumes), p.volume_mm3, rel_tol=1e-10, abs_tol=1e-6):
        raise ValueError("inconsistent plate volume")
    body = _blank(p.profile.outline, rounds, t)
    for xy, dia, lo, hi in tools:
        tool = _cylinder((*xy, 0.), (0., 0., 1.), dia/2, lo, hi)
        body = _solid(_cut_shape(body, tool))
    return body


def _measure(solid, expected):
    """Match complete through walls and annular shoulders independently of solid subtraction."""
    report = plate_bore_map(solid)
    remaining = list(report["bores"])
    if not report["passed"] or report["slots"] or len(remaining) != len(expected):
        raise ValueError("unrecognized or changed plate openings")
    for wanted in expected:
        matches = [b for b in remaining if b["through"]
                   and b["kind"] == wanted["kind"]
                   and math.dist(b["span_mm"], wanted["span_mm"]) <= 2e-6
                   and math.dist(b["center_mm"], wanted["center_mm"]) <= 2e-6
                   and abs(b["diameter_mm"]-wanted["diameter_mm"]) <= 2e-6
                   and (b["kind"] == "simple" or b["face"] == wanted["face"]
                        and math.dist(b["counterbore_mm"], wanted["counterbore_mm"]) <= 2e-6)]
        if len(matches) != 1:
            raise ValueError(f"missing or changed opening at {wanted['center_mm']}")
        remaining.remove(matches[0])
    return report


def export_counterbore_plate(p: ResolvedPart, source: bytes | None = None, *, source_to_part=None) -> dict:
    """Reconstruct the stock and cuts from IR. The optional transform maps STEP into part coordinates."""
    if source_to_part is not None:
        if source is None:
            raise ValueError("source registration requires STEP bytes")
        _rigid_matrix(source_to_part)
    reference = _read(source) if source is not None else None
    if source_to_part is not None:
        reference = _mounted(reference, source_to_part[:3])
    body = _build(p)
    restored, raw = _roundtrip({"Plate": body})
    saved = restored["Plate"]
    expected = [dict(center_mm=i.uv, face=h.face, diameter_mm=h.drill, counterbore_mm=h.cbore,
                     kind=h.type, span_mm=(0., p.thickness)) for h in p.holes for i in h.instances]
    reading = _measure(saved, expected)
    if (not math.isclose(reading["volume_mm3"], p.volume_mm3, rel_tol=1e-9, abs_tol=1e-6)
            or not _difference(body, saved)["same_solid"]):
        raise ValueError("counterbore plate changed on STEP roundtrip")
    difference = _difference(reference, saved) if reference is not None else None
    if difference and difference["same_solid"]:
        _measure(reference, expected)
    return dict(scope="counterbore_plate", passed=difference is None or difference["same_solid"],
                source_checked=source is not None, source_to_part=source_to_part,
                source_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                difference=difference, volume_mm3=reading["volume_mm3"], bounds_mm=reading["bounds_mm"],
                holes=reading["bores"], corner_radius_mm=p.profile.data["corner_radius"],
                step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                native_verified=False, production_release=False)
