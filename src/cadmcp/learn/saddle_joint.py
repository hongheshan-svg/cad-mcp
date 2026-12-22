"""Measure a full cylindrical clearance wall, its bent seat and a coaxial receiver."""
import math

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import matmul
from ..jaw_fit import _area
from ..jaw_pickup import _face_area
from ..selection_order import screening_only
from .locator_walls import _items
from .port_seat import _frame, _surfaces
from .span_resize import _join
from .step_access import _cylinder
from .step_change import _cut
from .step_pair import _bounds, _mounted, _overlap, _read

_EPS = 1e-6


def _wall(shape, diameter):
    walls, planes = _surfaces(shape, host=True, diameter=None)
    walls = [(lo, hi, face) for lo, hi, d, face in walls if d is not None and abs(d-diameter) <= _EPS]
    if not walls:
        raise ValueError("no registered cylinder at the requested diameter")
    lo = min(row[0] for row in walls)
    hi = max(row[1] for row in walls)
    if (not math.isclose(sum(_face_area(row[2]) for row in walls), math.pi*diameter*(hi-lo),
                         rel_tol=1e-7, abs_tol=1e-5)
            or not any(abs(y-hi) <= _EPS for y, _ in planes)):
        raise ValueError("expected an uninterrupted cylindrical wall up to the entry plane")
    return lo, hi


def _disk_area(plate, gauge):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    def caps(body, sense):
        for f in _items(body, TopAbs_FACE, "Face"):
            surface = BRepAdaptor_Surface(f)
            if surface.GetType() == GeomAbs_Plane:
                plane = surface.Plane()
                sign = -1 if (f.Orientation() == TopAbs_REVERSED) == plane.Direct() else 1
                if sense*sign*plane.Axis().Direction().Y() >= 1-1e-12 and abs(plane.Location().Y()) <= _EPS:
                    yield f

    return math.fsum(_area(a, b) for a in caps(plate, 1) for b in caps(gauge, -1))


def _cyl(at, radius, low, high):
    return _cylinder(at, (0., 1., 0.), radius, low, high)


def _export(part, revised, transform):
    import base64
    import hashlib
    from ..ir.assembly_resolve import invert_rigid
    from .bench_export import _roundtrip
    from .span_resize import _mass
    from .step_change import _difference

    if not math.isclose(_mass(part), _mass(revised), rel_tol=1e-9, abs_tol=1e-5):
        raise ValueError("material changed outside the relocated bore")
    expected = _mounted(revised, invert_rigid(transform)[:3])
    back, raw = _roundtrip({"trial": expected})
    if not _difference(expected, back["trial"])["same_solid"]:
        raise ValueError("bore relocation changed during export")
    return dict(step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                production_release=False, new_stock_required=True)


def _blind_void(q, host, entry, bottom):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Pnt, gp_Dir, gp_Ax2

    from .channel_export import _solid
    from .step_change import _cut_shape, _difference

    radius = q.pilot_diameter_mm/2
    probe = _cyl((0., 0., 0.), radius+.05, bottom-2*radius, entry)
    void = _solid(_cut_shape(probe, host))
    tip = _bounds(void)[0][1]
    if tip <= bottom-2*radius+_EPS:
        raise ValueError("blind hole not isolated from internal passages")
    ideal = _cyl((0., 0., 0.), radius, bottom, entry)
    if tip < bottom-_EPS:
        axis = gp_Ax2(gp_Pnt(0., bottom, 0.), gp_Dir(0., -1., 0.))
        ideal = _join(ideal, BRepPrimAPI_MakeCone(axis, radius, 0., bottom-tip).Solid())
    if not _difference(ideal, void)["same_solid"]:
        raise ValueError("expected one cylindrical pilot with flat or conical end")
    return void, tip


def _relocate(q, frame, ear, host, blank, entry, bottom, inner, delta):
    from ..ir.assembly_resolve import translate
    from .channel_export import _solid
    from .step_change import _cut_shape

    void, tip = _blind_void(q, host, entry, bottom)
    stock = _join(host, void)
    moved = _mounted(void, translate(*delta)[:3])
    if _cut(moved, stock)["count"]:
        raise ValueError("new drill point escapes receiver")
    receiver = _solid(_cut_shape(stock, moved))
    clearance = _solid(_cut_shape(blank, _cyl(delta, q.clearance_diameter_mm/2, inner-.01, .01)))
    return dict(ear=_export(ear, clearance, matmul(frame, q.ear.pose)),
                receiver=_export(host, receiver, matmul(frame, q.receiver.pose)),
                drill_tip_depth_mm=entry-tip, offset=q.export_offset)


@screening_only
def inspect_joint(q, load):
    frame = _frame(q)

    def local(ref):
        return _mounted(_read(load(ref.part)), matmul(frame, ref.pose)[:3])

    ear, host = local(q.ear), local(q.receiver)
    fixed = {k: local(ref) for k, ref in q.obstacles.items()}
    inner, seat = _wall(ear, q.clearance_diameter_mm)
    bottom, entry = _wall(host, q.pilot_diameter_mm)
    if abs(seat) > _EPS or inner < entry-_EPS:
        raise ValueError("seat datum or grip stack inconsistent")
    origin = (0., 0., 0.)
    hole_r, pilot_r = q.clearance_diameter_mm/2, q.pilot_diameter_mm/2
    head_r = q.head_diameter_mm/2
    ear_plug = _cyl(origin, hole_r, inner, 0.)
    host_plug = _cyl(origin, pilot_r, bottom, entry)
    if (_overlap(ear, ear_plug)[0] or _overlap(host, host_plug)[0]
            or _overlap(ear, _cyl(origin, hole_r, inner-1e-3, 1e-3))[0]):
        raise ValueError("not an open clearance hole or pilot")
    # Fill the known straight intervals for design comparison only. The
    # blind point is excluded from projection and all claims about stock.
    blank, base = _join(ear, ear_plug), _join(host, host_plug)
    checks = []
    for length in sorted(q.lengths_mm):
        low = length+entry-q.axial_loss_mm
        high = length+entry+q.axial_loss_mm
        spare = entry-bottom-high
        checks.append(dict(length_mm=length, projection_mm=[low, high], straight_reserve_mm=spare,
                           closed_gap_reserve_mm=spare-max(0., inner-entry),
                           within_straight_depth=low >= q.minimum_projection_mm and spare > _EPS))

    def trial(shift):
        pos = [sum(x*y for x, y in zip(row[:3], shift)) for row in frame[:3]]
        issues = []
        head = _cyl(pos, head_r, 0., q.head_height_mm)
        area = _disk_area(blank, head)
        missing = math.pi*head_r**2-area
        if missing < -1e-5:
            raise ValueError("inconsistent bearing area")
        hits = _overlap(ear, head)[0]
        expanded = _cyl(pos, head_r+q.radial_loss_mm, 0., q.approach_mm)
        driver = _cyl(pos, q.driver_diameter_mm/2+q.radial_loss_mm, q.head_height_mm, q.approach_mm)
        support = _disk_area(blank, expanded)
        if (missing > 1e-5 or math.pi*(head_r+q.radial_loss_mm)**2-support > 1e-5):
            issues.append("partial_seat")
        if hits or _overlap(ear, expanded)[0]:
            issues.append("head_sweep")
        if (_overlap(host, expanded)[0] or _overlap(host, driver)[0]
                or _overlap(host, _cyl(pos, q.shank_mm/2+q.radial_loss_mm, entry, 0.))[0]
                or inner-entry > _EPS and _overlap(ear, _cyl(pos, q.shank_mm/2+q.radial_loss_mm, entry, inner))[0]):
            issues.append("stack_obstruction")
        if _overlap(ear, driver)[0]:
            issues.append("driver_access")
        if q.shank_mm/2+q.radial_loss_mm >= hole_r-_EPS:
            issues.append("radial_play")
        if _cut(_cyl(pos, hole_r, inner, 0.), blank)["count"]:
            issues.append("ear_breakout")
        web = _cyl(pos, pilot_r+q.pilot_web_mm+q.radial_loss_mm, bottom, entry)
        if _cut(web, base)["count"]:
            issues.append("pilot_web")
        stem = _cyl(pos, q.shank_mm/2+q.radial_loss_mm, -max(q.lengths_mm), q.approach_mm)
        collisions = [key for key, solid in fixed.items()
                      if any(_overlap(solid, probe)[0] for probe in (stem, expanded, driver))]
        if collisions:
            issues.append("neighbor_access")
        if not any(item["within_straight_depth"] for item in checks):
            issues.append("no_length")
        return dict(center_mm=[x+y for x, y in zip(q.center_mm, shift)], head_overlap_mm3=hits,
                    unsupported_disk_mm2=max(0., missing), obstacles=collisions, issues=issues,
                    status="review" if issues else "trial_only")

    trials = {k: trial(v) for k, v in q.offsets_mm.items()}
    exported = None
    if q.export_offset and not trials[q.export_offset]["issues"]:
        shift = q.offsets_mm[q.export_offset]
        delta = [sum(x*y for x, y in zip(row[:3], shift)) for row in frame[:3]]
        exported = _relocate(q, frame, ear, host, blank, entry, bottom, inner, delta)
    collars = None
    if q.collars:
        from .saddle_collar import assess_collars

        _blind_void(q, host, entry, bottom)
        collars = assess_collars(q, frame, ear, blank, host, fixed, inner, entry, bottom, trial(origin))
    return dict(status="hold", basis=q.basis, input_sha256=spec_digest(q.model_dump(mode="json")),
                collars=collars,
                ear_thickness_mm=-inner, gap_mm=inner-entry, grip_mm=-entry, pilot_mm=entry-bottom,
                lengths=checks, current=trial(origin), trials=trials, trial=exported,
                thread_verified=False, bearing_strength_verified=False, drill_point_verified=False,
                clamp_load_verified=False, motion_authorized=False)
