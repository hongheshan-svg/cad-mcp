"""Check nominal swept solids and track changes of contact at the requested endpoints."""
from ..ir.assembly_resolve import translate
from .assembly_change import _bind
from .contact_sweep import box_separation, contact_sweep, swept_bounds
from .step_pair import _bounds, _mounted, _overlap
from .translation import _gap

_EPS = 1e-6


def _position(body, other):
    overlap, _ = _overlap(body, other)
    gap = 0. if overlap else _gap(body, other)
    state = "overlap" if overlap else "touching" if gap <= _EPS else "separated"
    return dict(overlap_mm3=overlap, gap_mm=gap, state=state)


def _probe(probe, bodies, bounds):
    name = probe.moving
    body = bodies[name]
    initial, rows = {}, []
    for distance in probe.offsets_mm:
        delta = [0., 0., 0.]
        delta["XYZ".index(probe.axis)] = distance
        moved = _mounted(body, translate(*delta)[:3], copy=False)
        box = swept_bounds(bounds[name], delta)
        neighbors, blocked, unresolved, lost, gained = {}, [], [], [], []
        skipped = 0
        for key, other in bodies.items():
            if key == name:
                continue
            if box_separation(box, bounds[key]) > _EPS:
                skipped += 1
                continue
            if key not in initial:
                initial[key] = _position(body, other)
            end = _position(moved, other)
            path = contact_sweep(body, other, delta)
            a, b = initial[key]["state"], end["state"]
            if "overlap" in (a, b, path["status"]):
                blocked.append(key)
            elif path["status"] not in ("no_nominal_overlap", "box_separated"):
                unresolved.append(key)
            if (a, b) == ("touching", "separated"):
                lost.append(key)
            if (a, b) == ("separated", "touching"):
                gained.append(key)
            neighbors[key] = dict(end=end, path=path)
        status = "overlap" if blocked else "unresolved" if unresolved else "no_nominal_overlap"
        rows.append(dict(offset_mm=distance, status=status, blocked_by=blocked, unresolved=unresolved,
                         lost_contact=lost, gained_contact=gained, neighbors=neighbors,
                         separated_by_bounds=skipped))
    return dict(moving=name, axis=probe.axis, initial=initial, trials=rows,
                nominal_offsets_mm=[row["offset_mm"] for row in rows if row["status"] == "no_nominal_overlap"])


def inspect(request, data):
    bodies = {label: s for label, _, s in _bind(request.assembly, data).values()}
    bounds = {key: _bounds(s) for key, s in bodies.items()}
    results = []
    for probe in request.probes:
        try:
            results.append(_probe(probe, bodies, bounds))
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise ValueError(f"{probe.moving} / {probe.axis}: {exc}") from exc
    return dict(basis=request.basis, scene_sha256=request.assembly.scene.sha256,
                probes=results, body_count=len(bodies), tolerance_mm=_EPS,
                scope="nominal_geometry", restraint_verified=False, production_release=False)
