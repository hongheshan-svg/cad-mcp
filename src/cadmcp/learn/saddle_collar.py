"""Keep both holes fixed. Check a turned collar with its narrow end toward the ear."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import invert_rigid, matmul, rotate_xyz
from ..ir.resolve import MIN_SHAFT_BORE_WALL_MM
from ..saddle_joint import collar_job
from .bench_export import _roundtrip
from .channel_export import _solid
from .saddle_joint import _EPS, _cyl, _disk_area
from .span_resize import _join
from .step_access import _cylinder
from .step_change import _cut_shape, _difference
from .step_pair import _overlap, _volume


def _export(study, item, frame):
    job = collar_job(study, item)
    h = item.foot_height_mm
    end = h + item.flange_height_mm

    def stock(d, low, high):
        return _cylinder((0., 0., 0.), (0., 0., 1.), d/2, low, high)

    blank = _join(stock(item.foot_diameter_mm, 0., h), stock(item.flange_diameter_mm, h, end))
    shape = _solid(_cut_shape(blank, stock(item.bore_mm, -.01, end+.01)))
    back, raw = _roundtrip({"collar": shape})
    if (not math.isclose(job["volume_mm3"], _volume(back["collar"]), rel_tol=1e-7)
            or not _difference(shape, back["collar"])["same_solid"]):
        raise ValueError("collar geometry changed on export")
    return dict(job=job, step_base64=base64.b64encode(raw).decode("ascii"),
                sha256=hashlib.sha256(raw).hexdigest(), production_release=False,
                pose=matmul(invert_rigid(frame), rotate_xyz(-90., 0., 0.)))


def _flat_limit(blank):
    """Distance to the nearest trim on the planar seat after filling the ear hole."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX
    from OCP.gp import gp_Pnt
    from .locator_walls import _items
    from .translation import _gap

    op = ShapeUpgrade_UnifySameDomain(blank, True, True, False)
    op.Build()
    unified = op.Shape()
    origin = BRepBuilderAPI_MakeVertex(gp_Pnt(0., 0., 0.)).Vertex()
    # The last cylindrical hole may have been filled, so inspect faces directly.
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    seats = []
    for face in _items(unified, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if (surface.GetType() == GeomAbs_Plane and abs(surface.Plane().Axis().Direction().Y()) >= 1-1e-12
                and _gap(origin, face) <= _EPS):
            seats.append(face)
    if len(seats) != 1:
        raise ValueError("ambiguous filled seat plane")
    guard = _EPS + max(BRep_Tool.MaxTolerance_s(seats[0], kind)
                       for kind in (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX))
    radius = min(_gap(origin, edge) for edge in _items(seats[0], TopAbs_EDGE, "Edge"))
    return radius, guard


def assess_collars(q, frame, ear, blank, host, fixed, inner, entry, bottom, direct):
    study = q.collars
    e, t = study.radial_error_mm, study.height_error_mm
    origin = (0., 0., 0.)
    gap = max(0., inner-entry)

    flat, guard = _flat_limit(blank)

    def check(item):
        # The screw can be off the clearance axis. The loose collar can float
        # further by the entire radial play of the largest bore on the shank.
        foot, flange, bore = item.foot_diameter_mm/2, item.flange_diameter_mm/2, item.bore_mm/2
        play = max(0., bore+e-study.shank_min_mm/2)
        shift = q.radial_loss_mm+play
        land = foot-e-max(bore+e, q.clearance_diameter_mm/2+shift)
        head_reserve = flange-e-q.head_diameter_mm/2-play
        height = item.foot_height_mm+item.flange_height_mm
        issues = [v for v in direct["issues"] if v in ("radial_play", "ear_breakout", "pilot_web")]
        wall = foot-bore-2*e
        min_od = 2*max(MIN_SHAFT_BORE_WALL_MM+bore+2*e,
                       study.minimum_land_mm+e+max(bore+e, q.clearance_diameter_mm/2+shift))
        max_od = 2*(flat-guard-shift-e)
        if wall < MIN_SHAFT_BORE_WALL_MM:
            issues.append("thin_wall")
        if bore-e <= q.shank_mm/2+_EPS:
            issues.append("bore_clearance")
        if land < study.minimum_land_mm:
            issues.append("bearing_land")
        if head_reserve <= _EPS:
            issues.append("head_overhang")
        if q.approach_mm < height+2*t+max(q.lengths_mm)+q.head_height_mm:
            issues.append("short_approach")
            return dict(status="review", issues=issues)
        foot_sweep = _cyl(origin, foot+shift+e, 0., q.approach_mm)
        if item.foot_diameter_mm >= max_od or math.pi*(foot+shift+e)**2-_disk_area(blank, foot_sweep) > 1e-5:
            issues.append("foot_off_flat")
        flange_sweep = _cyl(origin, flange+shift+e, item.foot_height_mm-t, q.approach_mm)
        head = _cyl(origin, q.head_diameter_mm/2+q.radial_loss_mm, height-2*t, q.approach_mm)
        driver = _cyl(origin, q.driver_diameter_mm/2+q.radial_loss_mm,
                      height-2*t+q.head_height_mm, q.approach_mm)
        probes = (foot_sweep, flange_sweep, head, driver)
        if any(_overlap(body, probe)[0] for body in (ear, host) for probe in probes):
            issues.append("entry_obstruction")
        stem_r = q.shank_mm/2+q.radial_loss_mm
        if (_overlap(host, _cyl(origin, stem_r, entry, 0.))[0]
                or gap > _EPS and _overlap(ear, _cyl(origin, stem_r, entry, inner))[0]):
            issues.append("stack_obstruction")
        obstacles = [name for name, body in fixed.items() if any(_overlap(body, g)[0] for g in probes)]
        if obstacles:
            issues.append("neighbor_access")
        lengths = []
        for length in sorted(q.lengths_mm):
            low = length+entry-height-q.axial_loss_mm-2*t
            high = length+entry-height+q.axial_loss_mm+2*t+gap
            reserve = entry-bottom-high
            # Include the whole gap in the longest possible inward reach.
            stem = _cyl(origin, stem_r, entry-max(0., high), q.approach_mm)
            hits = [key for key, body in fixed.items() if _overlap(body, stem)[0]]
            lengths.append(dict(length_mm=length, projection_mm=[low, high], straight_reserve_mm=reserve,
                                obstacles=hits, eligible=low >= q.minimum_projection_mm and reserve > _EPS and not hits))
        if not any(row["eligible"] for row in lengths):
            issues.append("no_length")
        reversed_end = _cyl(origin, flange, 0., item.flange_height_mm)
        return dict(status="review" if issues else "trial_only", issues=issues, obstacles=obstacles,
                    lengths=lengths, grip_mm=height-entry, radial_float_mm=play,
                    foot_od_min_mm=min_od, foot_od_flat_limit_mm=max_od, wall_lower_mm=wall,
                    flat_reserve_mm=(max_od-item.foot_diameter_mm)/2,
                    land_lower_mm=land, head_reserve_mm=head_reserve,
                    reversed_overlap_mm3=_overlap(ear, reversed_end)[0])

    results = {k: check(v) for k, v in study.options.items()}
    trial = None
    if study.export and not results[study.export]["issues"]:
        trial = _export(study, study.options[study.export], frame)
    return dict(flat_radius_mm=flat, guard_mm=guard, options=results, trial=trial,
                closure_bound_mm=gap, orientation="foot_to_ear",
                closure_motion_verified=False, strength_verified=False, production_release=False)
