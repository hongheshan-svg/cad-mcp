"""Replay a pickup plate job one through cut at a time, then inspect its exported STEP."""
from hashlib import sha256
import math

from ..errors import CadError
from ..ir import PartSpec
from ..ir.resolve import resolve_part
from ..standards import tap_drill
from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _EPS, _passage, _same
from .backed_pattern import _replay
from .bench_export import _roundtrip
from .plate_bore_map import _ends
from .step_change import _difference
from .step_pair import _bounds, _read, _volume
from .stepped_plate import _blank


def _layout(part, plate):
    """Use the declared pitches and offset independently of the resolved grid positions."""
    params = plate.parameters
    length, width, thickness, pitch, mount, span, shift = _numbers(
        [params.get(k) for k in ("Length", "Width", "Thick", "MountPitch", "MountD", "Span", "ShiftX")], 7)
    if (plate.base_type != "extrude" or not plate.profile or plate.profile.shape != "rect"
            or plate.profile.data["corner_radius"] or plate.tube_stock or plate.cylinder_seat or plate.gear
            or plate.pockets or plate.bosses or plate.finishes or min(length, width, thickness, pitch, mount, span) <= 0
            or len(part.features) != len(plate.holes) or not 2 <= len(plate.holes) <= 3):
        raise ValueError("expected a rectangular pickup plate with two or three hole groups")
    stock = (-length/2, -width/2, 0., length/2, width/2, thickness)
    b = plate.bbox
    if math.dist(stock, (b.xmin, b.ymin, b.zmin, b.xmax, b.ymax, b.zmax)) > _EPS:
        raise ValueError("stock differs from pickup plate dimensions or datum")
    first, second, *key = plate.holes
    if first.name == "AirPorts":
        stem = tap_drill(part.features[0].size)
    elif first.name == "Stems":
        stem, = _numbers([params.get("StemD")], 1)
    else:
        raise ValueError("expected Stems or AirPorts")
    if second.name != "Mount" or key and key[0].name != "KeyPin":
        raise ValueError("expected Mount and optional KeyPin")
    targets = [(stem, [(shift-span/2, 0.), (shift+span/2, 0.)]),
               (mount, [(-pitch/2, 0.), (pitch/2, 0.)])]
    if key:
        feature = part.features[-1]
        if not feature.positions or len(feature.positions) != 1:
            raise ValueError("expected one registered key pin position")
        size, = _numbers([feature.size], 1)
        targets.append((size, [tuple(_numbers(feature.positions[0], 2))]))
    checked = []
    for group, (diameter, axes) in zip(plate.holes, targets, strict=True):
        tapped = group.name == "AirPorts"
        if (group.type != ("tapped" if tapped else "simple") or not group.through or group.face != "top"
                or group.at is not None or group.depth != thickness or group.slot or group.cbore or group.csink
                or group.drill_point_depth or group.intermediate_recesses or tapped and group.thread_depth != thickness
                or diameter <= 0 or abs(group.drill-diameter) > _EPS or len(group.instances) != len(axes)):
            raise ValueError(f"unsupported or mismatched pickup bore: {group.name}")
        for axis, inst in zip(axes, sorted(group.instances, key=lambda i: i.uv), strict=True):
            if math.dist(inst.xyz, (*axis, thickness)) > _EPS or inst.normal != (0, 0, 1):
                raise ValueError(f"wrong pickup bore position: {group.name}")
            if (min(length/2-abs(axis[0]), width/2-abs(axis[1])) <= diameter/2
                    or any(math.dist(axis, other) <= (diameter+d)/2 for other, d in checked)):
                raise ValueError(f"pickup bore touches another opening or edge: {group.name}")
            checked.append((axis, diameter))
    return stock, targets


def export_trial(part: PartSpec | dict) -> tuple[bytes, dict]:
    """Replay the part field of a pickup job. Tapped ports are represented by pilots only."""
    try:
        spec = PartSpec.model_validate(part.model_dump() if isinstance(part, PartSpec) else part)
        plate = resolve_part(spec)
        stock, targets = _layout(spec, plate)
    except (CadError, AttributeError, TypeError, ArithmeticError) as exc:
        raise ValueError(f"invalid pickup plate: {exc}") from exc

    t = plate.thickness
    blank = shape = _blank(plate.profile.outline, {}, t)
    stock_volume = _volume(blank)
    if not _same(stock_volume, math.prod(plate.bbox.size)) or math.dist(sum(_bounds(blank), ()), stock) > _EPS:
        raise ValueError("pickup plate blank differs from the declared stock")
    steps, tools = [], []
    for group, (d, axes) in zip(plate.holes, targets, strict=True):
        before, holes = _volume(shape), []
        loss = math.pi*(d/2)**2*t
        for axis in axes:
            tool = (axis, d, 0., t)
            drilled = _replay(shape, [tool], restore=False)
            delta = _difference(shape, drilled)
            removed = delta["removed"]
            if (delta["added"]["count"] or removed["count"] != 1 or not _same(removed["volume_mm3"], loss)
                    or math.dist(removed["regions"][0]["centroid_mm"], (*axis, t/2)) > _EPS):
                raise ValueError(f"unexpected material removal: {group.name} at {axis}")
            holes.append(dict(center_mm=axis, diameter_mm=d, removed_mm3=removed["volume_mm3"]))
            tools.append(tool)
            shape = drilled
        after = _volume(shape)
        if not _same(before-after, loss*len(axes)):
            raise ValueError(f"pickup group volume mismatch: {group.name}")
        steps.append(dict(feature=group.name, before_mm3=before, after_mm3=after, removed_mm3=before-after,
                          expected_removed_mm3=loss*len(axes), holes=holes))

    _, raw = _roundtrip({"PickupPlate": shape})
    saved = _read(raw)
    volume, bounds = _volume(saved), _bounds(saved)
    if (not _same(volume, plate.volume_mm3) or math.dist(sum(bounds, ()), stock) > _EPS
            or not _difference(shape, saved)["same_solid"]):
        raise ValueError("pickup STEP changed on readback")
    walls, ends = _walls(saved, 2), _ends(saved)
    if len(walls) != len(tools):
        raise ValueError("unexpected pickup opening count")
    for axis, d, lo, hi in tools:
        hole = _passage(axis, walls, ends, 1, "pickup")
        if math.dist((d, lo, hi), (hole["diameter_mm"], *hole["span_mm"])) > 2*_EPS:
            raise ValueError(f"wrong pickup STEP opening at {axis}")
    if not _difference(blank, _replay(saved, reversed(tools), restore=True))["same_solid"]:
        raise ValueError("reverse replay did not recover the pickup plate stock")
    return raw, dict(passed=True, sha256=sha256(raw).hexdigest(), volume_mm3=volume, stock_mm3=stock_volume,
                     removed_mm3=stock_volume-volume, bounds_mm=bounds, steps=steps, hole_count=len(tools),
                     roundtrip_same_solid=True, inverse_same_solid=True, thread_verified=False,
                     lifting_verified=False, native_verified=False, production_release=False)
