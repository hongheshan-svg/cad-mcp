"""Two-hole anchor below a seat, with straight upward fastener access."""
import math

from ..ir.assembly_resolve import translate
from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _EPS, _area_at, _contact, _gauge, _passage, _planes, _same
from .pad_support import _area
from .plate_bore_map import _ends
from .port_body import _residual
from .step_change import _cut_shape
from .step_pair import _bounds, _common, _mounted, _require_solid
from .translation import _distance


def _pair(shape, diameter, row_y=None):
    walls = _walls(shape, 2)
    ends = _ends(shape)
    axes = sorted({(x, y) for x, y, d, _, _ in walls if abs(d-diameter) <= _EPS
                   and (row_y is None or abs(y-row_y) <= _EPS)})
    if len(axes) != 2 or abs(axes[0][1]-axes[1][1]) > _EPS:
        raise ValueError("expected two unambiguous holes on one X-parallel row")
    anchor = row_y is None
    return [_passage(axis, walls, ends, 2 if anchor else 1, "anchor" if anchor else "seat")
            for axis in axes]


def _ring(axis, inner, outer, bottom, top):
    return _cut_shape(_gauge(axis, outer, bottom, top), _gauge(axis, inner, bottom-1, top+1))


def inspect_anchor(seat, anchor, *, row_y_mm, pilot_mm, clearance_bore_mm, shank_mm,
                   head_diameter_mm, head_height_mm, tool_diameter_mm, align=True):
    """Check a measured hole pair and a conservative full projected bearing ring.

    Both solids arrive in the original world pose. Optional alignment translates
    only the anchor. Shank and head swept cylinders stop at the mating face and
    shoulder respectively. The tool ends at the exposed head face. The pilot
    stays unthreaded, with no assumed screw length or driver engagement.
    """
    _numbers([row_y_mm, pilot_mm, clearance_bore_mm, shank_mm, head_diameter_mm,
              head_height_mm, tool_diameter_mm], 7)
    if (type(align) is not bool or not 0 < pilot_mm < shank_mm < head_diameter_mm
            or min(clearance_bore_mm, head_height_mm, tool_diameter_mm) <= _EPS):
        raise ValueError("invalid mounting or tool dimensions")
    bottom, top = (v[2] for v in _bounds(_require_solid(seat)))
    low, mating = (v[2] for v in _bounds(_require_solid(anchor)))
    holes = _pair(anchor, clearance_bore_mm)
    pilots = _pair(seat, pilot_mm, row_y_mm)
    offsets = [[u-v for u, v in zip(p["center_mm"], h["center_mm"], strict=True)]
               for h, p in zip(holes, pilots, strict=True)]
    if math.dist(*offsets) > _EPS:
        raise ValueError("mounting hole pitch differs")
    shift = [*offsets[0], bottom-mating] if align else [0., 0., 0.]
    dx, dy, dz = shift
    anchor = _mounted(anchor, translate(*shift)[:3], copy=False)
    low, mating = low+dz, mating+dz
    gap = bottom-mating
    if gap < -_EPS or _common(anchor, seat) > 0:
        raise ValueError("anchor penetrates seat or lies on wrong side")
    patches = _contact(anchor, seat, bottom) if abs(gap) <= _EPS else []
    area = math.fsum(map(_area, patches))
    issues = [] if area > _EPS else ["no_contact"]
    rows = []
    for hole, pilot in zip(holes, pilots, strict=True):
        x, y = hole["center_mm"]
        axis = (x+dx, y+dy)
        target = pilot["center_mm"]
        offset = math.dist(axis, target)
        if (hole["face"] != "bottom" or hole["kind"] != "counterbore"
                or abs(hole["span_mm"][1]+dz-mating) > _EPS
                or math.dist(pilot["span_mm"], (bottom, top)) > 2*_EPS):
            raise ValueError("expected upward counterbore and full-thickness seat pilot")
        bore, recess = hole["counterbore_mm"]
        clearance = hole["diameter_mm"]
        shoulder = hole["span_mm"][0]+dz+recess
        tail = shoulder-head_height_mm
        entry = min(low, tail)-1.
        # Probe the entire approach, including anchor geometry below the local
        # opening. An unobstructed counterbore does not imply a clear approach.
        head_overlap = _common(anchor, _gauge(axis, head_diameter_mm, entry, shoulder))
        # Exclude intentional shoulder contact when measuring lateral access.
        head_gap, _ = _distance(_gauge(axis, head_diameter_mm, entry, shoulder-recess/2),
                                anchor, (0.,)*3)
        shank_gap, shank_overlap = _distance(_gauge(axis, shank_mm, entry, mating), anchor, (0.,)*3)
        tool_gap, tool_overlap = _distance(_gauge(axis, tool_diameter_mm, entry, tail), anchor, (0.,)*3)
        local = []
        if offset > _EPS:
            local.append("axis_mismatch")
        if shank_gap <= _EPS or shank_overlap or clearance-shank_mm <= 2*_EPS:
            local.append("shank_blocked")
        if head_overlap or head_gap <= _EPS or bore-head_diameter_mm <= 2*_EPS:
            local.append("head_blocked")
        if recess < head_height_mm-_EPS:
            local.append("head_protrudes")
        if tool_gap <= _EPS or tool_overlap:
            local.append("tool_blocked")
        if _residual(_ring(target, pilot["diameter_mm"], shank_mm, bottom, top), seat):
            local.append("incomplete_pilot_land")
        ring = math.pi*max(0., head_diameter_mm**2-clearance**2)/4
        interface = 0.
        if head_diameter_mm-clearance <= 2*_EPS:
            local.append("no_head_bearing")
        else:
            column = _ring(axis, clearance, head_diameter_mm, shoulder, mating)
            bearing = _area_at(_planes(anchor, shoulder, -1), axis, head_diameter_mm, shoulder)
            if not _same(bearing, ring) or _residual(column, anchor):
                local.append("incomplete_head_support")
            interface = _area_at(patches, axis, head_diameter_mm, bottom)
            if not _same(interface, ring):
                local.append("incomplete_interface_ring")
        rows.append(dict(anchor_xy_mm=axis, seat_xy_mm=target, centre_offset_mm=offset,
                         pilot_mm=pilot["diameter_mm"], pilot_depth_mm=pilot["depth_mm"],
                         clearance_bore_mm=clearance, grip_mm=mating-shoulder,
                         head_bore_mm=bore, recess_mm=recess, shoulder_z_mm=shoulder,
                         ring_area_mm2=ring, interface_ring_mm2=interface,
                         head_radial_mm=(bore-head_diameter_mm)/2, shank_radial_mm=(clearance-shank_mm)/2,
                         head_recess_mm=recess-head_height_mm, shank_gap_mm=shank_gap, tool_gap_mm=tool_gap,
                         head_entry_gap_mm=head_gap,
                         head_overlap_mm3=head_overlap, shank_overlap_mm3=shank_overlap,
                         tool_overlap_mm3=tool_overlap, issues=local))
        issues.extend(local)
    return dict(passed=not issues, issues=list(dict.fromkeys(issues)), shift_mm=shift,
                plane_gap_mm=gap, contact_area_mm2=area, rows=rows, thread_verified=False,
                surroundings_checked=False, strength_verified=False, production_release=False)
