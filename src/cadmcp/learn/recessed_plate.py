"""Build a two-level slotted plate from IR, independently of the comparison STEP."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import translate
from ..ir.recessed_plate import recessed_geometry
from ..ir.resolve import ResolvedPart
from ..stepped_joint import _rigid_matrix
from ..traverse_trial import _walls
from .bench_export import _roundtrip
from .channel_export import _solid
from .recessed_slots import recessed_slots
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _mounted, _read, _volume


def _build(p):
    from .step_access import _cylinder
    from .stepped_plate import _blank, _slot

    t = p.thickness
    shape = _blank(p.profile.outline, {}, t)
    for h in p.holes:
        for inst in h.instances:
            if h.slot:
                tool = _slot(*h.capsule(inst), t)
            else:
                tool = _cylinder((*inst.uv, 0.), (0., 0., 1.), h.drill/2, -1., t+1)
            shape = _solid(_cut_shape(shape, tool))
            if h.cbore:
                diameter, depth = h.cbore
                rear = _cylinder((*inst.uv, 0.), (0., 0., 1.), diameter/2, -1., depth)
                shape = _solid(_cut_shape(shape, rear))
    for pocket in p.pockets:
        head = pocket["profile"].data
        x, y = head["center"]
        half = (head["length"]-head["width"])/2
        dx, dy = (half, 0.) if head["angle"] % 180 == 0 else (0., half)
        depth = pocket["depth"]
        tool = _slot((x-dx, y-dy), (x+dx, y+dy), head["width"]/2, depth)
        # The common slot sweep starts one millimetre below its local datum.
        tool = _mounted(tool, translate(0., 0., t-depth+1)[:3])
        shape = _solid(_cut_shape(shape, tool))
    return shape


def _measure(solid, data, thickness, *, allow_split=False):
    merged = False
    try:
        slots = recessed_slots(solid)
    except ValueError:
        if not allow_split:
            raise
        # Consecutive cutter passes can leave coplanar patches on one shoulder.
        # Never use the merged shape for the original-versus-rebuilt comparison.
        from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain

        op = ShapeUpgrade_UnifySameDomain(solid, True, True, False)
        op.Build()
        unified = op.Shape()
        if not _difference(solid, unified)["same_solid"]:
            raise ValueError("recessed plate changed when joining split faces")
        solid, merged = unified, True
        slots = recessed_slots(solid)
    walls = _walls(solid, 2)

    def dimensions(row):
        return (*row["center_mm"], row["angle_deg"], row["pitch_mm"], row["slot_width_mm"],
                row["head_width_mm"], *row["slot_z_mm"], *row["head_z_mm"])

    def verify(actual, planned):
        remaining = list(actual)
        for expected in planned:
            hits = [r for r in remaining if math.dist(r, expected) <= 2e-6]
            if len(hits) != 1:
                raise ValueError("missing or changed recessed plate opening")
            remaining.remove(hits[0])
        if remaining:
            raise ValueError("unexpected recessed plate openings")

    verify(map(dimensions, slots), map(dimensions, data["slots"]))
    verify(walls, ((*hole, 0., thickness) if len(hole) == 3 else hole for hole in data["bores"]))
    holes = [dict(center_mm=(x, y), diameter_mm=d, span_mm=(a, b)) for x, y, d, a, b in sorted(walls)]
    return slots, holes, merged


def export_recessed_plate(p: ResolvedPart, source: bytes | None = None, *, source_to_part=None) -> dict:
    """Reopen the nominal plate. A source is required for independent material comparison."""
    if p.base_type != "extrude" or p.bosses or p.gear or p.cylinder_seat or p.tube_stock:
        raise ValueError("expected a prismatic recessed plate")
    data = recessed_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
    if not data or not math.isclose(data["volume"], p.volume_mm3, abs_tol=1e-6, rel_tol=1e-10):
        raise ValueError("unsupported recessed plate or inconsistent volume")
    reference = _read(source) if source is not None else None
    if source_to_part is not None:
        if reference is None:
            raise ValueError("source registration requires STEP bytes")
        _rigid_matrix(source_to_part)
        reference = _mounted(reference, source_to_part[:3])
    shape = _build(p)
    restored, raw = _roundtrip({"Plate": shape})
    saved = restored["Plate"]
    volume = _volume(saved)
    if (not math.isclose(volume, data["volume"], abs_tol=1e-6, rel_tol=1e-9)
            or not _difference(shape, saved)["same_solid"]):
        raise ValueError("recessed plate changed on STEP roundtrip")
    slots, holes, _ = _measure(saved, data, p.thickness)
    difference = _difference(reference, saved) if reference is not None else None
    merged = False
    if difference is not None and difference["same_solid"]:
        _, _, merged = _measure(reference, data, p.thickness, allow_split=True)
    return dict(scope="recessed_plate", passed=difference is None or difference["same_solid"],
                source_checked=source is not None, source_to_part=source_to_part, source_faces_merged=merged,
                source_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                difference=difference, volume_mm3=volume, bounds_mm=_bounds(saved), holes=holes, slots=slots,
                step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                thread_verified=False, native_verified=False, production_release=False)
