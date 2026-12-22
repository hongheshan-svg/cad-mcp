"""Nominal pusher motion in the registered landing frame, with a floating product."""
import math
from itertools import combinations

from .step_pair import _bounds, _common
from .translation import _box_gap, _distance, _gap

_ZERO = (0., 0., 0.)
_NEAR = 1.e-5
_GUARD = 1.e-6


def _delta(axis, length):
    return tuple(x*length for x in axis)


def _approach(moving, fixed, axis, limit, budget):
    """Conservative advancement on a pair of single solids, including the endpoint.

    The actual distance at a sample bounds the next translation from below.
    A grazing or parallel near miss is *not* proof of physical contact.
    """
    from .indexed_landing import _move

    lower = _box_gap(_bounds(moving), _bounds(fixed), _ZERO, _delta(axis, limit))
    if lower > _NEAR:
        return dict(status="separated", box_lower_mm=lower, checks=0)
    x = 0.
    for count in range(1, budget+1):
        part = _move(moving, _delta(axis, x))
        gap = _gap(part, fixed)
        if gap <= _NEAR:
            return dict(status="near", travel_mm=x, gap_mm=gap, checks=count,
                        overlap_mm3=_common(part, fixed) if gap <= _GUARD else 0.)
        if x == limit:
            return dict(status="separated", checks=count)
        x = min(limit, x+gap-_GUARD)
    return dict(status="unresolved", checks=budget)


def _pairs(moving, product, stationary):
    for key, shape in moving.items():
        for group, items in (("fixture", stationary), ("product", product)):
            for name, solid in items.items():
                yield key, shape, group, name, solid


def _sample(moving, product, stationary, offset):
    data = []
    for key, shape, group, name, solid in _pairs(moving, product, stationary):
        gap, volume = _distance(shape, solid, offset)
        data.append(dict(member=key, group=group, obstacle=name, gap_mm=gap, overlap_mm3=volume))
    return data


def _inspect(q, product, stationary, moving, slide):
    from .indexed_landing import _move, _unit

    spec = q.pusher
    axis = _unit(q.slide.toward)
    limit = spec.stroke_mm
    pad, target = spec.pad, spec.component
    contact = _approach(moving[pad], product[target], axis, limit, q.curve_budget)
    internal = [dict(pair=[a, b], overlap_mm3=_common(moving[a], moving[b]))
                for a, b in combinations(moving, 2)]
    issues = ["internal_pusher_overlap"] if any(row["overlap_mm3"] for row in internal) else []
    result = dict(basis=spec.basis, pad=pad, component=target, toward=q.slide.toward,
                  pad_approach=contact, internal=internal, issues=issues, status="hold",
                  proximity_mm=_NEAR, stroke_limit_mm=limit, motion_authorized=False,
                  production_release=False, seal_verified=False, deformation_modeled=False)
    if contact["status"] != "near" or contact["travel_mm"] <= _NEAR or contact["overlap_mm3"]:
        issues.append("pad_approach_unresolved")
        return result, moving
    first = contact["travel_mm"]
    follow = math.dist(slide, _ZERO)
    stop = first+follow
    if stop > limit:
        issues.append("stroke_short_of_stop")
        return result, moving

    # Product is stationary until pad approach, moves in unison until the stop,
    # and is fixed thereafter. Eliminate the zero-relative-speed interval.
    paths = []
    for key, shape, group, name, solid in _pairs(moving, product, stationary):
        if group == "product" and key == pad and name == target:
            continue
        relative = group == "product"
        length = limit-follow if relative else limit
        check = _approach(shape, solid, axis, length, q.curve_budget)
        row = dict(member=key, group=group, obstacle=name, relative_limit_mm=length, check=check)
        if check["status"] == "near":
            x = check["travel_mm"]
            travel = x+follow if relative and x > first else x
            row.update(at_stroke_mm=travel, from_stop_mm=travel-stop)
            issues.append("other_contact_before_or_at_stop" if travel <= stop+_NEAR else "other_contact_after_stop")
        elif check["status"] != "separated":
            issues.append("other_path_unresolved")
        paths.append(row)
    seated = {k: _move(v, slide) for k, v in product.items()}
    offset = _delta(axis, stop)
    positions = {k: _move(v, offset) for k, v in moving.items()}
    at_stop = _sample(positions, seated, stationary, _ZERO)
    at_limit = _sample(moving, seated, stationary, _delta(axis, limit))
    if spec.thread:
        result["at_limit_immobile"] = _sample(moving, product, {}, _delta(axis, limit))
        for row in result["at_limit_immobile"]:
            if (row["member"], row["obstacle"]) != (pad, target) and row["gap_mm"] <= _NEAR:
                issues.append("other_contact_immobile")
    for tag, rows in (("stop", at_stop), ("limit", at_limit)):
        for r in rows:
            if r["overlap_mm3"]:
                pair = r["member"] == pad and r["group"] == "product" and r["obstacle"] == target
                issues.append(("pad" if pair else "other")+"_overlap_at_"+tag)
    result.update(issues=sorted(set(issues)), paths=paths, follow_mm=follow,
                  stop_stroke_mm=stop, stop_offset_mm=offset, at_stop=at_stop, at_limit=at_limit,
                  scope="rigid_free_state_near_contact_then_assumed_follow_then_fixed_product")
    return result, positions


def _bracket(result, row, reopened, axis, probe):
    at = row["at_stroke_mm"]
    name = row["obstacle"]
    pair = dict(member=row["member"], obstacle=name, at_stroke_mm=at)
    relative = row["group"] == "product"
    if not relative:
        if not name.startswith("finish/"):
            return dict(pair, status="outside_scene")
        name = name.removeprefix("finish/")
    if at-probe < 0 or at+probe > result["stroke_limit_mm"]:
        return dict(pair, status="outside_stroke")
    first = result["pad_approach"]["travel_mm"]
    stop = result["stop_stroke_mm"]
    samples = []
    for stroke in (at-probe, at+probe):
        # Reopened members are at the stop. Undo any product displacement
        # still to come at this sample before measuring their relative gap.
        delta = stroke-stop
        if relative:
            delta = min(0., stroke-first)+max(0., stroke-stop)
        gap, volume = _distance(reopened[row["member"]], reopened[name], _delta(axis, delta))
        samples.append(dict(stroke_mm=stroke, gap_mm=gap, overlap_mm3=volume))
    hit = samples[0]["gap_mm"] > _NEAR and samples[1]["overlap_mm3"] > 0.
    return dict(pair, status="gap_then_overlap" if hit else "not_confirmed", samples=samples)


def _recheck(result, reopened, probe):
    from .indexed_landing import _unit

    axis = _unit(result["toward"])
    checks = [("at_stop", 0.), ("at_limit", result["stroke_limit_mm"]-result["stop_stroke_mm"])]
    if "at_limit_immobile" in result:
        checks.append(("at_limit_immobile", result["stroke_limit_mm"]-result["pad_approach"]["travel_mm"]))
    for key, x in checks:
        # The remote pickup fixtures are intentionally outside the exported local scene.
        offset = _delta(axis, x)
        for r in result[key]:
            name = r["obstacle"]
            if r["group"] == "fixture":
                if not name.startswith("finish/"):
                    continue
                name = name.removeprefix("finish/")
            gap, volume = _distance(reopened[r["member"]], reopened[name], offset)
            if (abs(gap-r["gap_mm"]) > 1.e-5 or
                    not math.isclose(volume, r["overlap_mm3"], abs_tol=1.e-5, rel_tol=1.e-6)):
                raise ValueError("pusher clearance or overlap changed on STEP readback")
    report = dict(local_pairs_rechecked=True, stop_stroke_mm=result["stop_stroke_mm"])
    if probe is not None:
        report["brackets"] = [_bracket(result, row, reopened, axis, probe)
                              for row in result["paths"] if "at_stroke_mm" in row]
    return report
