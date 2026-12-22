"""Enclose every axial station of a rotating STEP fitting, including its inserted tip."""
from itertools import combinations
import math

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import apply, invert_rigid, matmul, translate
from ..port_order import plan_order
from .locator_walls import _items
from .port_seat import _registration
from .port_spacing import _radius
from .step_pair import _bounds, _mounted, _overlap, _read, _volume


def _geometry(shape):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX

    tolerance = max(BRep_Tool.MaxTolerance_s(shape, k) for k in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE))
    faces = [_bounds(f) for f in _items(shape, TopAbs_FACE, "Face")]
    if not faces or len(faces) > 4096:
        raise ValueError("expected 1 to 4096 boundary faces per solid")
    return dict(tolerance_mm=tolerance, faces=faces)


def _fixed(solid, axes):
    geom = _geometry(solid)
    projections = geom["projections"] = {}
    for axis in axes:
        i, j = (axis+1) % 3, (axis+2) % 3
        planes = []
        for angle in (15, 30, 45, 60, 75):
            c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
            rows = [[0.]*4 for _ in range(3)]
            rows[0][i], rows[0][j], rows[1][i], rows[1][j], rows[2][axis] = c, s, -s, c, 1.
            lo, hi = _bounds(_mounted(solid, rows, copy=False))
            planes.extend(((c, s, lo[0], hi[0]), (-s, c, lo[1], hi[1])))
        projections[axis] = planes
    return geom


def _fitting(port, load, radii):
    frame, _, shape, _, gap, _, _, _ = _registration(port, load(port.host), load(port.fitting))
    world = invert_rigid(frame)
    geom = _geometry(shape)
    boxes, levels = [], []
    key = (port.fitting.sha256, tuple(map(tuple, matmul(frame, port.fitting_pose))))
    if key not in radii:
        radii[key] = _radius(shape)
    limit = radii[key]
    for lo, hi in geom["faces"]:
        # The registration frame is a signed permutation and translation.
        coords = list(zip(apply(world, lo), apply(world, hi)))
        boxes.append(([min(t) for t in coords], [max(t) for t in coords]))
        radius = math.hypot(*(max(abs(lo[i]), abs(hi[i])) for i in (0, 2)))
        levels.append((lo[1], min(limit, radius)))
    # At every axial section the furthest radius occurs on the boundary.
    # During outward withdrawal each face can reach all higher stations.
    steps = []
    for start, radius in sorted(levels, key=lambda t: (t[0], -t[1])):
        if not steps or radius > steps[-1][1]:
            steps.append((start, radius))
    geom.update(steps=steps, faces=boxes, shoulder_gap_mm=gap,
                axis="XYZ".index(port.outward[1]), sign=1 if port.outward[0] == "+" else -1)
    return geom


def _window(host, window):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .step_change import _cut_shape, _solid

    lo, hi = _bounds(host)
    if any(a < x-1e-6 or b > y+1e-6 for a, b, x, y in zip(window.low_mm, window.high_mm, lo, hi)):
        raise ValueError("passage window outside host bounds")
    box = BRepPrimAPI_MakeBox(gp_Pnt(*window.low_mm), gp_Pnt(*window.high_mm)).Solid()
    void = _solid(_cut_shape(box, host))
    if not 1e-7 < _volume(void) < _volume(box)-1e-7:
        raise ValueError("expected both stock and one local void")
    return void


def _pair(a, b, offset, required, guard):
    from .translation import _gap

    shifted = _mounted(a, translate(*offset)[:3], copy=False)
    gap = _gap(shifted, b)
    overlap = _overlap(shifted, b)[0] if gap <= 1e-6 else 0.
    status = "overlap" if overlap else "separated" if gap > required+guard else "review"
    return dict(status=status, gap_mm=gap, overlap_mm3=overlap, required_mm=required, guard_mm=guard)


def _checks(q, fixed, geometry, load):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE

    def tolerance(body):
        return max(BRep_Tool.MaxTolerance_s(body, k) for k in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE))

    windows, cache = {}, {}
    for name, check in q.passages.items():
        port = q.ports[check.host_port]
        host = _mounted(_read(load(port.host)), port.host_pose[:3])
        for w in (check.first, check.second):
            key = (check.host_port, w.low_mm, w.high_mm)
            if key not in windows:
                body = _window(host, w)
                windows[key] = body, tolerance(body)

    def inspect(offsets):
        def measure(key, a, b, first, second, required, guard):
            delta = tuple(x-y for x, y in zip(offsets[first], offsets[second]))
            if (key, delta) not in cache:
                cache[key, delta] = _pair(a, b, delta, required, guard+1e-6)
            return cache[key, delta]

        fixed_pairs, passages = [], {}
        for a, b in combinations(sorted(fixed), 2):
            guard = q.relative_error_mm+geometry[a]["tolerance_mm"]+geometry[b]["tolerance_mm"]
            row = measure((a, b), fixed[a], fixed[b], a, b, q.clearance_mm, guard)
            fixed_pairs.append(dict(parts=[a, b], **row))
        for name, check in q.passages.items():
            a, b = check.first, check.second
            first, ta = windows[check.host_port, a.low_mm, a.high_mm]
            second, tb = windows[check.host_port, b.low_mm, b.high_mm]
            passages[name] = measure(name, first, second, a.anchor, b.anchor,
                                     check.required_web_mm, check.error_mm+ta+tb)
        return fixed_pairs, passages

    return inspect


def inspect_order(q, load):
    radii, fixed = {}, {}
    geometry = {name: _fitting(port, load, radii) for name, port in q.ports.items()}
    axes = {g["axis"] for g in geometry.values()}
    for name, obstacle in q.fixed.items():
        fixed[name] = _mounted(_read(load(obstacle.part)), obstacle.pose[:3])
        geometry[name] = _fixed(fixed[name], axes)
    return dict(input_sha256=spec_digest(q.model_dump(mode="json")),
                **plan_order(q, geometry, _checks(q, fixed, geometry, load)))
