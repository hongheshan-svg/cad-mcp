"""Build directional support bounds directly from the registered STEP solids."""
import math

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import rotate_xyz
from ..port_spacing import plan_spacing
from .port_seat import _registration
from .step_pair import _bounds, _mounted


def _radius(shape):
    # Each optimal bounding box supplies four support directions. Every
    # radial vector projects onto one of them by at least cos(pi/72).
    extent = 0.
    for i in range(18):
        bounds = _bounds(_mounted(shape, rotate_xyz(0., i*5., 0.)[:3], copy=False))
        extent = max(extent, *(abs(p[j]) for p in bounds for j in (0, 2)))
    return extent/math.cos(math.pi/72)


def inspect_spacing(q, load):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX

    profiles, parts, frames = {}, {}, {}
    for name, port in q.ports.items():
        frame, _, part, _, gap, _, _, conical = _registration(port, load(port.host), load(port.fitting))
        frames[name], parts[name] = frame, part
        tolerance = max(BRep_Tool.MaxTolerance_s(part, k) for k in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE))
        profiles[name] = dict(shoulder_gap_mm=gap, conical_entry=conical,
                              radius_upper_mm=_radius(part), tolerance_mm=tolerance,
                              fitting_sha256=port.fitting.sha256, host_sha256=port.host.sha256)

    def support(name, direction):
        def dot(row):
            return sum(x*y for x, y in zip(frames[name][row][:3], direction, strict=True))
        angle = math.degrees(math.atan2(dot(2), dot(0)))
        shape = _mounted(parts[name], rotate_xyz(0., angle, 0.)[:3], copy=False)
        return _bounds(shape)[1][0]

    return dict(input_sha256=spec_digest(q.model_dump(mode="json")), **plan_spacing(q, profiles, support))
