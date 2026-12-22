"""Rebuild a JawFit trial from its resolved part features in the part datum."""
from hashlib import sha256
import math

from ..errors import CadError
from ..ir import PartSpec
from ..ir.resolve import resolve_part
from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _EPS, _passage, _same
from .backed_pattern import _replay
from .bench_export import _roundtrip
from .channel_export import _solid
from .pad_support import _boolean
from .plate_bore_map import _ends
from .slot_bridge import _box
from .step_change import _difference
from .step_pair import _bounds, _mounted, _read, _volume
from .stepped_plate import _blank


def _rectangle(profile, limits):
    if (profile.shape != "rect" or profile.data["corner_radius"]
            or math.dist(profile.bbox2d, limits) > _EPS):
        raise ValueError("unexpected jaw pad profile")


def _land_blank(part, length, width, toe, step, thick):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    ll, lw, lh = _numbers([part.parameters.get(k) for k in ("LandL", "LandW", "LandH")], 3)
    if (not 0 < ll < toe or not 0 < lw <= width or lh <= 0 or step >= 0
            or abs(part.thickness-thick-step) > _EPS or len(part.bosses) != 2):
        raise ValueError("unsupported jaw contact land")
    x, y = length/2, width/2
    _rectangle(part.profile, (-x, x, -y, y))
    shape = _blank(part.profile.outline, {}, part.thickness)
    pads = [("MountPad", (toe-x, x, -y, y), -step),
            ("ContactPad", (-x, ll-x, -lw/2, lw/2), lh)]
    for pad, (name, limits, height) in zip(part.bosses, pads, strict=True):
        if (pad["name"] != name or pad["face"] != "top"
                or math.dist((pad["z0"], pad["height"]), (part.thickness, height)) > _EPS):
            raise ValueError("unexpected jaw boss location or height")
        _rectangle(pad["profile"], limits)
        boss = _box(*pad["profile"].bbox2d, pad["z0"], pad["z0"]+pad["height"])
        op = BRepAlgoAPI_Fuse(shape, boss)
        op.SimplifyResult(True, True)
        shape = _solid(_boolean(op))
    return shape, ll*lw*lh


def _prepare(part):
    p = part.parameters
    length, width, toe, step, thick, first, pitch, bore, recess, depth = _numbers(
        [p.get(k) for k in ("Length", "WidthZ", "Toe", "StepIn", "BaseT",
                            "First", "Pitch", "Bore", "Recess", "SeatDepth")], 10)
    if (part.base_type != "extrude" or part.tube_stock or part.gear or part.cylinder_seat
            or part.pockets or part.finishes or len(part.holes) != 1 or not part.profile
            or not 0 < toe < length or not step or thick+step <= 0 or not 0 <= depth < thick
            or not 0 < bore < recess or min(pitch, width, 2*(first-toe), 2*(length-first-pitch)) <= recess):
        raise ValueError("unsupported jaw stock or hole layout")
    x, y = length/2, thick/2
    land = any(key in p for key in ("LandL", "LandW", "LandH"))
    if land:
        shape, added = _land_blank(part, length, width, toe, step, thick)
        to_drill = to_part = None
        face, normal, yz = "bottom", (0, 0, -1), (0., 0.)
    else:
        expected = [(-x, -y), (x, -y), (x, y), (toe-x, y), (toe-x, y+step), (-x, y+step)]
        if (part.profile.shape != "polygon" or len(part.profile.outline) != 6 or part.bosses
                or abs(part.thickness-width) > _EPS
                or any(math.dist(pt, target) > _EPS for pt, target in zip(part.profile.outline, expected))):
            raise ValueError("unexpected stepped jaw profile")
        shape, added = _blank(part.profile.outline, {}, part.thickness), 0.
        # Rotate the front drilling direction into +Z for the independent
        # cylinder/shoulder reader. Return the STEP in the original part frame.
        to_drill = [[1, 0, 0, 0], [0, 0, -1, width/2], [0, 1, 0, y]]
        to_part = [[1, 0, 0, 0], [0, 0, 1, -y], [0, -1, 0, width/2]]
        face, normal, yz = "front", (0, -1, 0), (-y, width/2)
    stock = (length*thick+toe*step)*width+added
    if not _same(stock, _volume(shape)):
        raise ValueError("jaw blank volume differs from stepped stock")
    group, = part.holes
    if (group.name != "Fix" or group.face != face or not group.through or group.at is not None
            or group.type != ("counterbore" if depth else "simple") or group.slot or group.csink
            or group.intermediate_recesses or group.drill_point_depth or len(group.instances) != 2
            or math.dist((group.depth, group.drill), (thick, bore)) > _EPS
            or group.cbore != ((recess, depth) if depth else None)):
        raise ValueError("unexpected jaw mounting bore")
    tools = []
    for inst, pos in zip(sorted(group.instances, key=lambda i: i.xyz), (first-x, first+pitch-x)):
        if inst.normal != normal or math.dist(inst.xyz, (pos, *yz)) > _EPS:
            raise ValueError("jaw hole position differs from First and Pitch")
        axis = (inst.xyz[0], 0.)
        if group.cbore:
            tools.append((axis, recess, 0., depth))
        tools.append((axis, bore, depth, thick))
    return shape, to_drill, to_part, tools


def export_jaw(trial: dict) -> tuple[bytes, dict]:
    """Export one finished finger. No mounting or load-capacity claim is made."""
    if not isinstance(trial, dict) or not isinstance(trial.get("part"), dict):
        raise ValueError("expected a JawFit trial with a part specification")
    try:
        spec = PartSpec.model_validate(trial["part"])
        part = resolve_part(spec)
        if len(spec.features) != len(part.bosses)+1:
            raise ValueError("unsupported jaw feature")
        blank, to_drill, to_part, tools = _prepare(part)
    except (CadError, TypeError, ArithmeticError, AttributeError) as exc:
        raise ValueError(f"invalid jaw trial: {exc}") from exc
    start = _mounted(blank, to_drill) if to_drill else blank
    drilled = _replay(start, tools, restore=False)
    shape = _mounted(drilled, to_part) if to_part else drilled
    _, raw = _roundtrip({"StepJaw": shape})
    saved = _read(raw)
    volume, bounds, stock = _volume(saved), _bounds(saved), _volume(blank)
    loss = math.fsum(math.pi*(d/2)**2*(hi-lo) for _, d, lo, hi in tools)
    b = part.bbox
    if (not _same(volume, part.volume_mm3) or not _same(stock-volume, loss)
            or math.dist(sum(bounds, ()), (b.xmin, b.ymin, b.zmin, b.xmax, b.ymax, b.zmax)) > _EPS
            or not _difference(shape, saved)["same_solid"]):
        raise ValueError("jaw STEP geometry or material balance differs on readback")
    measured = _mounted(saved, to_drill) if to_drill else saved
    walls, ends = _walls(measured, 2), _ends(measured)
    if len(walls) != len(tools):
        raise ValueError("unexpected jaw opening count")
    group, = part.holes
    holes = []
    for inst in group.instances:
        hole = _passage((inst.xyz[0], 0.), walls, ends, 2 if group.cbore else 1, "jaw")
        if (math.dist((hole["diameter_mm"], *hole["span_mm"]), (group.drill, 0., group.depth)) > 2*_EPS
                or group.cbore and (hole["face"] != "bottom" or hole["kind"] != "counterbore"
                                    or math.dist(hole["counterbore_mm"], group.cbore) > 2*_EPS)):
            raise ValueError("jaw STEP bore or shoulder differs from Fix")
        holes.append(dict(entry_mm=inst.xyz, face=group.face, diameter_mm=hole["diameter_mm"],
                          through_mm=hole["span_mm"][1]-hole["span_mm"][0],
                          counterbore_mm=hole.get("counterbore_mm")))
    restored = _replay(measured, reversed(tools), restore=True)
    if not _difference(start, restored)["same_solid"]:
        raise ValueError("reverse replay did not recover the stepped jaw stock")
    return raw, dict(passed=True, sha256=sha256(raw).hexdigest(), volume_mm3=volume, bounds_mm=bounds,
                     stock_mm3=stock, removed_mm3=stock-volume, holes=holes, hole_count=len(holes),
                     roundtrip_same_solid=True, inverse_same_solid=True, native_verified=False,
                     production_release=False)
