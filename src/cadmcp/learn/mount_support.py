"""Inspect a registered, single-row installation in its mounting frame (mm)."""
import math

from .guide_support import _land
from .locator_walls import _items
from .pad_support import _area, _boolean
from .row_contact import _faces, _patch
from .step_pair import _bounds, _common

EPS = 1e-5


def _reach(patches, y, radius, extent, sign):
    """First uninterrupted strip of contact from the clearance rim, along signed X."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.gp import gp_Pnt

    ray = BRepBuilderAPI_MakeEdge(gp_Pnt(0, y, 0), gp_Pnt(sign*extent, y, 0)).Edge()
    spans = []
    for patch in patches:
        clipped = _boolean(BRepAlgoAPI_Common(patch, ray))
        for edge in _items(clipped, TopAbs_EDGE, "Edge"):
            spans.append(sorted(sign*pt[0] for pt in _bounds(edge)))
    end = radius
    for low, high in sorted(spans):
        if low > end+EPS:
            break
        end = max(end, high)
    return end if end > radius+EPS else 0.


def _unit_loads(offset, limits):
    """Normal point force at (offset,0), bolt resultants on x=0. No other reactions."""
    rows = []
    for force, arm in ((1., -limits[0]), (-1., limits[1])):
        row = dict(guide_force_z_N=force, extreme_arm_mm=arm, moment_y_Nmm=-force*offset)
        if arm <= EPS:
            row["status"] = "no_opposing_arm"
        else:
            # Moment balance requires C*arm >= abs(M). Vertical balance
            # gives sum(T)=C+Fz, with both total reactions nonnegative.
            compression = max(offset/arm, -force)
            row.update(status="necessary_only", compression_lower_N=compression,
                       bolt_row_tension_lower_N=compression+force)
        rows.append(row)
    return rows


def _exit(backing, tap, length):
    """Test the major diameter at the interface, then the requested protrusion."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from .step_access import _cylinder

    radius = float(tap.size[1:])/2
    if not 0 < radius <= 1e4:
        raise ValueError("invalid auxiliary thread diameter")
    point = (0., tap.y_mm, 0.)
    probe = _cylinder(point, (0., 0., -1.), radius, -1., 1.)
    area = math.pi*radius**2
    covered = math.fsum(_area(_boolean(BRepAlgoAPI_Common(face, probe))) for face in _faces(backing, 1))
    if covered > area+EPS:
        raise ValueError("invalid backing coverage")
    state = ("covered" if covered >= area-EPS else
             "partial" if covered > EPS else "no_planar_cover")
    result = dict(center_mm=point, size=tap.size, interface=state, covered_mm2=covered,
                  gauge_mm2=area, requested_exit_mm=length, exit_checked=False)
    if length is not None:
        gauge = _cylinder(point, (0., 0., -1.), radius, 0., length)
        overlap = _common(backing, gauge)
        result.update(exit_checked=True, overlap_mm3=overlap,
                      blocked=bool(covered > EPS or overlap > 0))
    return result


def check_mount_support(seat, design, backing):
    req = design.mount_support
    pieces = []
    area, limits = _patch(backing, seat, pieces=pieces)
    rear = -_bounds(seat)[0][0]
    radius = design.clearance_mm/2
    extent = max(map(abs, limits))+1.
    rows, failures = [], set()
    if area < req.min_nominal_area_mm2:
        failures.add("mount_contact_area")
    for index in range(design.count):
        y = (index-(design.count-1)/2)*design.pitch_mm
        point = (0., y, 0.)
        _, bottom = _land(seat, point, design.clearance_mm, -1)
        _, top = _land(backing, point, design.pilot_mm, 1)
        outer = min(top["inscribed_radius_mm"]-req.backing_break_mm,
                    bottom["inscribed_radius_mm"]-req.seat_break_mm)
        inner = max(radius+req.seat_break_mm, design.screws.major_mm/2+req.tap_entry_break_mm)
        band = outer-inner-req.band_loss_mm
        back, front = (_reach(pieces, y, radius, extent, sign) for sign in (-1, 1))
        overhang = max(0., rear-back)
        # The complete annulus gives a conservative reach even where the
        # centreline ray would miss a nearby cutout or oblique boundary.
        guaranteed = max(0., rear-(outer-req.band_loss_mm)) if band > 0 else None
        if band < req.min_band_mm-EPS:
            failures.add("mount_contact_band")
        if back < design.support_rear_mm-EPS:
            failures.add("interrupted_rear_support")
        if overhang > design.max_rear_overhang_mm+EPS:
            failures.add("measured_rear_overhang")
        if guaranteed is None or guaranteed > design.max_rear_overhang_mm+EPS:
            failures.add("rear_overhang_unresolved")
        needed = req.band_loss_mm+max(inner+req.min_band_mm, rear-design.max_rear_overhang_mm)
        rows.append(dict(center_mm=point, seat=bottom, backing=top, band_after_loss_mm=band,
                         inner_radius_mm=inner, outer_radius_mm=outer,
                         required_backing_radius_mm=needed+req.backing_break_mm,
                         required_seat_radius_mm=needed+req.seat_break_mm,
                         rear_reach_mm=back, front_reach_mm=front, rear_overhang_mm=overhang,
                         ring_overhang_upper_mm=guaranteed))
    loads = _unit_loads(design.axis_offset_mm, limits)
    if any(row["status"] == "no_opposing_arm" for row in loads):
        failures.add("missing_reaction_arm")
    exit_check = _exit(backing, design.row_tap, req.row_tap_exit_mm) if design.row_tap else None
    if exit_check and exit_check.get("blocked"):
        failures.add("row_tap_exit_blocked")
    return dict(request=req.model_dump(mode="json"), nominal_patch_mm2=area,
                support_x_limits_mm=limits, sites=rows, row_tap=exit_check,
                unit_normal_loads=loads, scope="nominal_single_row_no_other_supports",
                failures=sorted(failures), pressure_verified=False, preload_verified=False,
                production_release=False)
