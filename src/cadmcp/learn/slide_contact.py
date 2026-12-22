"""Probe the positive axial end of a measured translating member."""
import math

from ..ir.assembly_resolve import apply, matmul
from .step_pair import _mounted, _volume
from .tripod import _backed, _radius, _top


def assess_contact(request, contact, result, solid):
    moving = request.moving
    leaf = next((p for p in moving.occurrences if p.instance == contact.instance), None)
    source = contact.export
    if not leaf or (leaf.referenced_sha256, leaf.configuration) != (source.native_sha256, source.configuration):
        raise ValueError("contact export does not match moving occurrence")
    frame = matmul(moving.moving_from_assembly_mm, leaf.assembly_from_part_mm)
    # The existing face and backing probes operate along +Z. Permute XYZ to YZX.
    solid_mounted = _mounted(solid, [frame[1], frame[2], frame[0]])
    faces, center, level = _top(solid_mounted)
    for measured in moving.frames:
        if (measured.sha256, measured.configuration) == (source.native_sha256, source.configuration):
            x, y, z = apply(frame, measured.solid_center_mm)
            if (not math.isclose(_volume(solid), measured.volume_mm3, rel_tol=1e-6)
                    or math.dist(center, (y, z, x)) > 1e-4):
                raise ValueError("contact STEP differs from measured solid")
    radius = contact.diameter_mm/2 + math.sqrt(2)*request.offset_error_mm

    def probe(point):
        y, z = point["yz_mm"]
        distance = _radius(faces, y, z)
        return dict(yz_mm=[y, z], edge_margin_mm=distance-radius,
                    backed=distance > radius and _backed(solid_mounted, y, z, level, radius, contact.backing_mm))

    report = dict(instance=contact.instance, face_x_mm=level, required_radius_mm=radius,
                  backing_mm=contact.backing_mm, installation_verified=False)
    for kind in ("absolute", "increment"):
        if layout := result[kind]:
            report[kind] = dict(minimum=probe(layout["minimum"]),
                                comparisons=[probe(p) for p in layout["comparisons"]])
    return report
