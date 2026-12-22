"""Blind tap stock and continuous thread support on intersecting drilled passages."""
from decimal import Decimal

from .step_pair import _bounds, _overlap


def _shell_review(req, port, cuts, tools):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from .port_body import _cut, _turned

    origin, axis, _, _ = req.port_profile(port)
    tap = port.tap
    length = tap.thread_depth_mm
    radius = port.bands[0].diameter_mm/2
    inside = _turned(origin, axis, [(0, radius), (length, radius)])
    outside = _turned(origin, axis, [(0, tap.major_max_mm/2), (length, tap.major_max_mm/2)])
    ring = _cut(outside, inside)
    k = next(i for i, v in enumerate(axis) if v)
    hits = []
    for key, shapes in (("pilot", cuts), ("tap_envelope", tools)):
        for name, shape in shapes.items():
            if name == port.name:
                continue
            volume, solid = _overlap(ring, shape)
            if volume > 0:
                bounds = _bounds(solid)
                start = min((corner[k]-origin[k])*axis[k] for corner in bounds)
                hits.append(dict(other=name, source=key, status="overlap",
                                 first_intrusion_mm=max(0., start), common_mm3=volume))
            else:
                query = BRepExtrema_DistShapeShape(ring, shape)
                if not query.IsDone() or not query.NbSolution() or not query.Value() > 1e-6:
                    hits.append(dict(other=name, source=key, status="contact_or_unresolved",
                                     first_intrusion_mm=None, common_mm3=0.))
    return sorted(hits, key=lambda hit: hit["first_intrusion_mm"]
                  if hit["first_intrusion_mm"] is not None else float("inf"))


def _bottom(port):
    tap = port.tap
    # The point and any deeper stepped recess do not supply full tap stock.
    available = Decimal(str(port.bands[0].length_mm))-Decimal(str(tap.thread_depth_mm))
    return tap.process.budget(available)


def tap_review(req, cuts, stock, *, target=None, deep=None):
    """For a depth search, the shallow check is axial, the deep check lateral."""
    from .port_body import _pair, _residual, _turned

    taps = [p for p in req.ports if p.tap]
    if not taps:
        return None
    tools, checks, webs = {}, {}, []
    for port in taps:
        tap = port.tap
        process = tap.process
        # Use the full diameter through the entire lead and overtravel as a
        # conservative bound, not as a model of the actual tooth profile.
        reach = tap.thread_depth_mm+process.lead_mm+process.overtravel_mm
        origin, axis, _, _ = req.port_profile(port)
        radius = tap.major_max_mm/2
        tools[port.name] = _turned(origin, axis, [(0, radius), (reach, radius)])
        checks[port.name] = dict(thread_depth_mm=tap.thread_depth_mm, major_max_mm=tap.major_max_mm,
                                 envelope_depth_mm=reach, bottom=_bottom(port), reasons=[])
    for port in taps:
        row = checks[port.name]
        if deep is not True and target in (None, port.name) and row["bottom"]["margin_mm"] < 0:
            row["reasons"].append("tap_bottom_stock")
        if deep is False:
            continue
        if target is None and _residual(tools[port.name], stock):
            row["reasons"].append("tap_outside_stock")
        # Changing the last band of the target can remove material from a
        # neighbouring thread ring. It cannot move the target's own ring.
        if target == port.name:
            continue
        hits = (_shell_review(req, port, cuts, tools) if target is None else
                _shell_review(req, port, {target: cuts[target]}, {}))
        row["interruptions"] = hits
        if hits:
            row["reasons"].append("thread_ring_review")
    if deep is not False:
        for pair in req.pairs:
            if pair.intent != "isolate" or (target and target not in (pair.first, pair.second)):
                continue
            for a, b in (("pilot", "tap"), ("tap", "pilot"), ("tap", "tap")):
                if (a == "tap" and pair.first not in tools) or (b == "tap" and pair.second not in tools):
                    continue
                if target and (a != "pilot" or pair.first != target) and (b != "pilot" or pair.second != target):
                    continue
                left = (cuts if a == "pilot" else tools)[pair.first]
                right = (cuts if b == "pilot" else tools)[pair.second]
                webs.append(dict(first_cut=a, second_cut=b, **_pair(pair, left, right)))
    passed = not any(row["reasons"] for row in checks.values()) and all(
        w["status"] == "isolated" for w in webs)
    return dict(passed=passed, taps=checks, isolation=webs, production_release=False)
