"""Bind force arms and moving masses to the same installed coordinate system."""
import math
from itertools import product

from ..ir import PartSpec
from ..ir.assembly_resolve import apply, identity, invert_rigid, matmul
from ..ir.resolve import resolve_part
from ..twin_load import BoundedAccessory, MovingAccessory
from .step_leaf import _measure
from .step_pair import _volume_center


def _same_pose(a, b):
    return math.dist([x for row in a for x in row], [x for row in b for x in row]) < 1e-5


def load_context(request, drive, frame, load):
    g = request.guide
    q = g.twin_refit
    expected = [(g.sha256, identity()), (request.fork.sha256, request.fork.backing_from_part_mm)]
    forbidden = {s.sha256 for s in (g.rail, g.block, g.stop, q.rail, q.block, q)}
    if g.stop_mount:
        forbidden.add(g.stop_mount.sha256)
    excluded = (g.rail, g.block, g.stop, q.rail, q.block, request.cylinder.source)
    fixed_native = {item.native_sha256 for item in excluded}
    forbidden.add(request.cylinder.source.sha256)
    metrics, groups = measure_units([*q.loads.members, *q.loads.accessories], forbidden, fixed_native, load)
    for key, pose in expected:
        if not any(key == m.source.sha256 and _same_pose(pose, m.backing_from_part_mm) for m in q.loads.members):
            raise ValueError("missing moving plate or fork at the checked pose")
    plate = next(m for m in q.loads.members if m.source.sha256 == g.sha256
                 and _same_pose(m.backing_from_part_mm, identity()))
    return dict(metrics=metrics, groups=groups, frame=frame, axis=drive_axis(request, drive, frame),
                plate_instance=plate.instance)


def measure_units(units, forbidden, fixed_native, load):
    metrics, groups, instances = {}, {}, []
    for m in units:
        digest = None if isinstance(m, BoundedAccessory) else m.source.sha256
        matrix = m.backing_from_part_mm
        native = m.source.native_sha256
        if (digest in forbidden or native in fixed_native
                or any(((digest is not None and digest == d) or native == n) and _same_pose(matrix, pose)
                       for d, n, pose in instances)):
            raise ValueError("fixed part, duplicate pose or separately counted slide in moving list")
        instances.append((digest, native, matrix))
        data = load(m.source)
        if isinstance(m, BoundedAccessory):
            continue
        if isinstance(m, MovingAccessory):
            if digest in metrics:
                raise ValueError("conflicting moving mass methods for the same STEP")
            if digest not in groups:
                solids = []
                _measure(m.body_count, data, _capture=solids)
                groups[digest] = [_volume_center(shape) for shape in solids]
            if len(groups[digest]) != m.body_count:
                raise ValueError("accessory solid count mismatch")
        elif digest not in metrics:
            from .step_pair import _read

            metrics[digest] = _volume_center(_read(data))
    return metrics, groups


def drive_axis(request, drive, frame):
    axis = matmul(matmul(frame, request.backing_from_cylinder_mm), invert_rigid(drive["cylinder"]["frame_mm"]))
    if math.dist([a[0] for a in axis[:3]], [0., 0., 1.]) > 1e-6:
        raise ValueError("axial actuator not parallel to rail travel")
    return [axis[0][3], axis[1][3]]


def revised_masses(members, instance, fit, datum):
    """Project the old uniform density interval onto a derived plate only."""
    out = []
    for item in members:
        if item["instance"] != instance:
            out.append(item)
            continue
        if not math.isclose(item["volume_mm3"], fit["original_volume_mm3"], rel_tol=1e-8):
            raise ValueError("plate volume differs from the registered moving instance")
        ratio = fit["revised_volume_mm3"]/item["volume_mm3"]
        out.append(dict(instance=instance, derived_part_no=fit["plate_no"], source_step_sha256=item["step_sha256"],
                        center_mm=[a-b for a, b in zip(fit["revised_center_mm"], datum, strict=True)],
                        volume_mm3=fit["revised_volume_mm3"], mass_model="trial_scaled_uniform_density",
                        mass_range_kg=[kg*ratio for kg in item["mass_range_kg"]]))
    return out


def moving_masses(loads, context, datum):
    common = []
    for m in loads.members:
        vol, center = context["metrics"][m.source.sha256]
        xyz = apply(matmul(context["frame"], m.backing_from_part_mm), center)
        estimated = vol*m.density_kg_m3/1e9
        common.append(dict(instance=m.instance, basis=m.basis, native_sha256=m.source.native_sha256,
                           step_sha256=m.source.sha256, configuration=m.source.configuration, volume_mm3=vol,
                           center_mm=[a-b for a, b in zip(xyz, datum, strict=True)],
                           declared_kg=m.mass_kg, volume_mass_kg=estimated, difference_kg=estimated-m.mass_kg,
                           mass_range_kg=sorted([estimated, m.mass_kg])))
    common.extend(accessory_masses(loads.accessories, context, datum))
    return common, [a-b for a, b in zip(context["axis"], datum[:2], strict=True)]


def accessory_masses(accessories, context, datum):
    common = []
    for m in accessories:
        frame = matmul(context["frame"], m.backing_from_part_mm)
        if isinstance(m, BoundedAccessory):
            points = product(*zip(*m.center_box_mm, strict=True))
            extra = dict(local_center_box_mm=m.center_box_mm, mass_model="assumed_local_centroid_box")
        else:
            metrics = context["groups"][m.source.sha256]
            points = [point for _, point in metrics]
            volumes = [vol for vol, _ in metrics]
            total = math.fsum(volumes)
            extra = dict(step_sha256=m.source.sha256, body_volumes_mm3=volumes, volume_mm3=total,
                         effective_density_range_kg_m3=[kg*1e9/total for kg in m.unit_mass_range_kg],
                         mass_model="unit_total_unknown_shares_uniform_within_each_solid")
        centers = [[a-b for a, b in zip(apply(frame, point), datum, strict=True)] for point in points]
        common.append(dict(instance=m.instance, basis=m.basis, native_sha256=m.source.native_sha256,
                           configuration=m.source.configuration, center_vertices_mm=centers,
                           mass_range_kg=list(m.unit_mass_range_kg), **extra))
    return common


def plate_masses(specs, bottom):
    """Both hole grids are symmetric through holes. Only the top recess shifts the centroid."""
    masses = []
    for key in ("Adapter", "Spacer"):
        part = resolve_part(PartSpec(**specs[key]["part"]))
        height = part.bbox.zmax
        if not part.mass_kg or not part.volume_mm3:
            raise ValueError("unknown adapter density")
        y = height/2
        for hole in part.holes:
            if not hole.through or hole.face != "top":
                raise ValueError("expected a through pattern")
            if hole.cbore:
                diameter, depth = hole.cbore
                removed = len(hole.instances)*math.pi*(diameter**2-hole.drill**2)*depth/4
                y -= removed*(height-depth)/2/part.volume_mm3
        masses.append(dict(instance=key, center_mm=[0., bottom+y, 0.], mass_range_kg=[part.mass_kg]*2))
        bottom += height
    return masses
