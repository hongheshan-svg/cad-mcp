"""Derive single-wall trial cuts from coaxial pin, guide and solid interference evidence."""
import base64
import hashlib
import math

from ..traverse_trial import _walls
from .bench_export import _match, _measure, _roundtrip
from .channel_export import _solid
from .paired_span import _audit, _EPS
from .step_access import _cylinder
from .step_change import _difference
from .step_pair import _bounds, _common, _overlap
from .translation import _gap


def _same(a, b):
    return math.isclose(a, b, abs_tol=_EPS, rel_tol=1e-8)


def _locate(site, src):
    pin, guide, wall = (src[k] for k in (site.pin, site.guide, site.support))
    i = "XYZ".index(site.axis)
    volume, common = _overlap(pin, wall)
    if volume <= _EPS:
        raise ValueError("no pin intersection")
    low, high = (p[i] for p in _bounds(common))
    t = high-low
    if t <= _EPS or t > site.max_wall_mm+_EPS:
        raise ValueError("wall thickness out of range")
    candidates = []
    shanks = _walls(pin, i, inner=False)
    support_ends = _bounds(wall)
    for u, v, gd, a, b in _walls(guide, i):
        for side in (1, -1):
            face = low if side == 1 else high
            if (abs(face-(b if side == 1 else a)) > _EPS
                    or abs(face-support_ends[int(side < 0)][i]) > _EPS):
                continue
            for x, y, pd, start, end in shanks:
                if (math.dist((x, y), (u, v)) <= _EPS and start <= min(low, a)+_EPS
                        and end >= max(high, b)-_EPS and
                        (end-high if side == 1 else low-start) >= site.breakthrough_mm-_EPS):
                    candidates.append(([x, y], pd, gd, side, face))
    if len(candidates) != 1:
        raise ValueError("need one coaxial shank through an adjacent guide and beyond one wall")
    center, pd, gd, side, face = candidates[0]
    # The feature inventory rounds to six decimals. Recover the actual
    # axis from the full interference before coincident-face Boolean checks.
    extents = [(a, b) for j, (a, b) in enumerate(zip(*_bounds(common))) if j != i]
    actual = [(a+b)/2 for a, b in extents]
    if math.dist(actual, center) > _EPS or any(abs(b-a-pd) > _EPS for a, b in extents):
        raise ValueError("interference does not span the full shank")
    center, pd = actual, extents[0][1]-extents[0][0]
    point = center.copy()
    point.insert(i, 0.)
    direction = [float(j == i) for j in range(3)]
    required = site.radial_budget_mm+site.min_clearance_mm
    if min((min(gd, site.diameter_mm)-pd)/2, _gap(pin, guide)) < required-_EPS or _common(pin, guide):
        raise ValueError("insufficient pin clearance at guide or proposed bore")
    if not _same(volume, math.pi*(pd/2)**2*t) or not _difference(
            common, _cylinder(point, direction, pd/2, low, high))["same_solid"]:
        raise ValueError("expected a full cylindrical interference")
    entry = point.copy()
    entry[i] = face
    return dict(site.model_dump(), entry_mm=entry, direction=side, wall_mm=t, interval_mm=[low, high],
                pin_diameter_mm=pd, guide_diameter_mm=gd, interference_mm3=volume)


def _tool(row, extra, extension):
    i = "XYZ".index(row["axis"])
    point = row["entry_mm"].copy()
    point[i] = 0.
    low, high = row["interval_mm"]
    return _cylinder(point, [float(j == i) for j in range(3)], row["diameter_mm"]/2+extra,
                     low-extension, high+extension)


def _ring(row, body, *, drilled):
    radius, extra = row["diameter_mm"]/2, row["min_ligament_mm"]
    expected = math.pi*((radius+extra)**2-(radius**2 if drilled else 0))*row["wall_mm"]
    if not _same(_common(body, _tool(row, extra, 0.)), expected):
        raise ValueError("incomplete wall or ligament")
    if not _same(_common(body, _tool(row, extra, row["breakthrough_mm"])), expected):
        raise ValueError("material beyond the wall in the breakthrough zone")


def _drill(row, body):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    _ring(row, body, drilled=False)
    tool = _tool(row, 0., row["breakthrough_mm"])
    op = BRepAlgoAPI_Cut(body, tool)
    if not op.IsDone():
        raise ValueError("cut failed")
    result = _solid(op.Shape())
    delta = _difference(body, result)
    removed = delta["removed"]["volume_mm3"]
    if (delta["added"]["count"] or delta["removed"]["count"] != 1
            or not _same(removed, math.pi*(row["diameter_mm"]/2)**2*row["wall_mm"])
            or _common(result, tool)):
        raise ValueError("unexpected material change")
    row["removed_mm3"] = removed
    return result


def _check(row, scene):
    i = "XYZ".index(row["axis"])
    pin, support = scene[row["pin"]], scene[row["support"]]
    _ring(row, support, drilled=True)
    expect = [x for j, x in enumerate(row["entry_mm"]) if j != i]
    expect.extend([row["diameter_mm"], *row["interval_mm"]])
    if not any(math.dist(b, expect) < _EPS for b in _walls(support, i)):
        raise ValueError("missing full bore")
    gaps = {key: _gap(pin, scene[row[key]]) for key in ("guide", "support")}
    net = min(gaps.values())-row["radial_budget_mm"]
    if net < row["min_clearance_mm"]-_EPS or _common(pin, support) or _common(pin, scene[row["guide"]]):
        raise ValueError("insufficient measured clearance")
    row.update(measured_gap_mm=gaps, residual_clearance_mm=net)


def relieve(request, data):
    if hashlib.sha256(data).hexdigest() != request.scene.sha256:
        raise ValueError("scene digest changed")
    solids = []
    _measure(len(request.bounds_mm), data, _capture=solids, max_count=48)
    indices = _match(solids, [a+b for a, b in request.bounds_mm.values()])
    src = {k: solids[i] for k, i in zip(request.bounds_mm, indices, strict=True)}
    out = src.copy()
    rows = []
    for site in request.sites:
        try:
            row = _locate(site, src)
            out[site.support] = _drill(row, out[site.support])
            rows.append(row)
        except ValueError as exc:
            raise ValueError(f"{site.name}: {exc}") from exc
    reopened, raw = _roundtrip(out, max_bytes=16 << 20)
    for name in {s.support for s in request.sites}:
        if not _difference(out[name], reopened[name])["same_solid"]:
            raise ValueError(f"reopened support differs: {name}")
    for row in rows:
        try:
            _check(row, reopened)
        except ValueError as exc:
            raise ValueError(f"{row['name']} after readback: {exc}") from exc
    scenes = dict(original=src, reopened=reopened)
    boxes = {stage: {k: _bounds(v) for k, v in items.items()} for stage, items in scenes.items()}
    pairs, counts = _audit(scenes, boxes, max(1., max(s.min_clearance_mm for s in request.sites)))
    if counts["reopened"]["new_or_larger"]:
        raise ValueError("new or increased interference after readback")
    trial = dict(sha256=hashlib.sha256(raw).hexdigest(), bounds_mm=boxes["reopened"], production_release=False)
    if request.export_trial:
        trial["step_base64"] = base64.b64encode(raw).decode("ascii")
    return dict(basis=request.basis, scene_sha256=request.scene.sha256, sites=rows, trial=trial,
                solid_count=len(src), pair_count=math.comb(len(src), 2), pairs=pairs, summary=counts,
                remaining_overlaps=counts["reopened"]["overlaps"], status="review_only",
                machining_scope="separate_support_only", strength_verified=False, motion_verified=False,
                mounting_verified=False, production_release=False)
