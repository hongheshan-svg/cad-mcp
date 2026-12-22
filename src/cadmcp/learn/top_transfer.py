"""Contact and reverse-release checks for a rigid top tool on a single horizontal part."""
import math

from ..ir.assembly_resolve import translate
from ..jaw_pickup import _face_area
from .arc_handling import check_handling
from .arc_slot import _body
from .row_contact import _faces, _patch
from .step_pair import _bounds, _mounted


def load_tools(spec, load):
    tools = {}
    for name, item in spec.tools.items():
        tool, loose = _body(load(item.part), "Z")
        if loose:
            raise ValueError("unattached shell in handling tool "+name)
        tools[name] = _mounted(tool, item.pose[:3])
    return tools


def contact_report(spec, tools, land, height):
    """Land ends at local Z=0. It must already exclude all holes and edge allowances."""
    issues, contacts = [], {}
    for key, shape in tools.items():
        bottom = _bounds(shape)[0][2]
        if bottom < height-1e-7:
            issues.append("tool_below_top:"+key)
            continue
        if key not in spec.feet_mm2:
            if bottom <= height+1e-7:
                issues.append("unregistered_contact:"+key)
            continue
        if abs(bottom-height) > 1e-7:
            issues.append("missing_contact:"+key)
            continue
        relative = _mounted(shape, translate(0., 0., -height)[:3])
        area = math.fsum(_face_area(face) for face in _faces(relative, -1))
        valid, _ = _patch(land, relative, allow_empty=True)
        required = spec.feet_mm2[key]
        contacts[key] = dict(footprint_mm2=area, supported_mm2=valid, required_mm2=required)
        if (area <= 0. or valid < required-1e-7
                or not math.isclose(area, valid, rel_tol=1e-9, abs_tol=1e-7)):
            issues.append("insufficient_top_land:"+key)
    return dict(contacts=contacts, issues=issues, passed=not issues, grip_verified=False)


def top_transfer(spec, tools, plate, fixed, centers):
    """Retrace the same segment set after releasing the placed part, without changing tool pose."""
    result = check_handling(plate, fixed, tools, centers, spec.clearance_mm)
    # At release every registered solid starts at or above the plate top.
    # Positive vertical motion therefore separates it from the seated plate.
    # Travel against the unchanged fixed obstacles is identical in reverse.
    rise = centers[1][2]-centers[2][2]
    separation = min(_bounds(t)[0][2] for t in tools.values()) - _bounds(plate)[1][2]
    if separation < -1e-7 or separation+rise <= spec.clearance_mm+1e-6:
        result["issues"].append("withdrawal_above_plate")
        result.update(passed=False, status="blocked")
    if result["passed"]:
        result["return_path"] = dict(bottom_centers_mm=list(reversed(centers)),
                                     horizontal_gap_lower_mm=separation+rise,
                                     basis="vertical_release_then_reverse_slide",
                                     requires_stationary_supported_plate=True)
    return result
