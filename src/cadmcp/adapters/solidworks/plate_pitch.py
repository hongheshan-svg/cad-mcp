"""Track the native first-to-last dimension that represents an evenly spaced hole row."""
from __future__ import annotations

import math

from ...detailing import vc
from .executor import MM, OpFailed, drawing_dimension_id
from .plate import TOL as GEOMETRY_TOL

DIM_TOL = 0.0005001  # mm, after the planner's three-decimal rounding


def plain_groups(part, operations, pitches):
    """Register unpitched, offset or multi-group holes with their own attachment sets."""
    holes = {h.name: h for h in part.holes}
    center = part.profile.data.get("center")
    result = {}
    for op in operations:
        if op.op != "through_hole_diameter" or op.args.get("deviations") or op.args["view"] != "top":
            continue
        ref = op.args["ref"]
        hole = holes.get(ref)
        if (not hole or not hole.plain_through_hole or hole.type != "simple"
                or pitches.get(ref + ".pitch", {}).get("through")):
            continue
        points = [list(i.xyz[:2]) for i in hole.instances]
        if center is not None and len(holes) == 1 and len(points) == 1 and math.dist(points[0], center) <= GEOMETRY_TOL:
            continue
        item = dict(ref=ref, view=op.args["view"], diameter=hole.drill, centers=points,
                    prefix=f"{len(points)}×" if len(points) > 1 else "", suffix=" 通")
        result[ref] = item
        op.args["plain_group"] = item
    return result


def planned(operations, part):
    holes = {hole.name: hole for hole in part.holes}
    callouts = {op.args["ref"]: op.args for op in operations
                if op.op == "through_hole_diameter" and not op.args.get("deviations")}
    result = {}
    for operation in operations:
        if operation.op != "overall_dimension" or not operation.args.get("pitch"):
            continue
        args = operation.args
        ref = args["ref"]
        # Disc coordinate dimensions share the native pitch pick mode with
        # hole rows, but refer to the two selected centers, not a row feature.
        if ref.startswith("cpos:") and not ref.endswith(".pitch"):
            continue
        hole = holes[ref.removesuffix(".pitch")]
        by_axis = sorted(hole.instances, key=lambda instance: vc(instance.xyz, args["axis"]))
        endpoints = sorted([*instance.xyz[:2], hole.drill] for instance in (by_axis[0], by_axis[-1]))
        result[ref] = {"args": args, "view": args["view"], "orient": args["orient"], "value": args["value"],
                       "prefix": args["prefix"], "suffix": args["suffix"], "witnesses": endpoints}
        callout = callouts.get(hole.name)
        if (callout and args["view"] in ("top", "bottom") and callout["view"] == args["view"]
                and hole.type == "simple" and hole.plain_through_hole
                and callout["prefix"] == f"{len(hole.instances)}×"):
            result[ref]["through"] = dict(ref=hole.name, diameter=hole.drill, prefix=callout["prefix"],
                                          suffix=callout["suffix"], centers=[list(i.xyz[:2]) for i in hole.instances])
    return result


def evidence(item, name):
    return {key: value for key, value in item.items() if key != "args"} | {"name": name}


def _witnesses(ex, annotation):
    points = []
    entities = ex._native_annotation_targets(annotation)
    for entity, kind in zip(entities, annotation.GetAttachedEntityTypes() or ()):
        if kind != ex._k("swSelEDGES", 1):
            continue
        curve = ex._qi(ex._qi(entity, "Edge").GetCurve(), "Curve")
        if curve is not None and curve.IsCircle():
            values = curve.CircleParams
            points.append([values[0] / MM, values[1] / MM, 2 * values[6] / MM])
    return points


def matches(ex, native, expected, *, affixes=True):
    display, row = native
    if (not row or row["kind"] != "linear" or not row["associative"] or not row["nominal"]
            or not math.isclose(row["value_mm"], expected["value"], rel_tol=0, abs_tol=DIM_TOL)):
        return False
    native_axis = 11 if expected["orient"] == "h" else 12
    if display.Type2 not in (2, native_axis):
        return False
    points = _witnesses(ex, display.GetAnnotation())
    if (len(points) != 2 or not all(math.isfinite(value) for point in points for value in point)
            or not any(all(math.dist(a, b) <= GEOMETRY_TOL for a, b in zip(ordered, expected["witnesses"]))
                       for ordered in (points, points[::-1]))):
        return False
    return not affixes or text(ex, display) == (expected["prefix"], expected["suffix"])


def text(ex, display):
    return (display.GetText(ex._k("swDimensionTextPrefix", 1)), display.GetText(ex._k("swDimensionTextSuffix", 2)))


def bind(ex, rows, planned, ref):
    keys = [key for key, native in rows.items() if matches(ex, native, planned)]
    if len(keys) != 1:
        raise OpFailed(f"SolidWorks legacy hole-row pitch {ref} is missing or ambiguous")
    return evidence(planned, keys[0])


def verify(ex, rows, expected, ref):
    if not matches(ex, rows.get(expected["name"], (None, None)), expected):
        raise OpFailed(f"SolidWorks did not save the planned associative hole-row pitch {ref}")
    for key, (display, row) in rows.items():
        if key == expected["name"] or not row or row["kind"] != "linear":
            continue
        prefix, suffix = text(ex, display)
        if not (isinstance(prefix, str) and "×" in prefix and "(=" in prefix and suffix == ")"):
            continue
        targets = sorted(_witnesses(ex, display.GetAnnotation()))
        if len(targets) == 2 and all(math.dist(a, b) <= GEOMETRY_TOL for a, b in zip(targets, expected["witnesses"])):
            raise OpFailed(f"{ref}: duplicate saved pitch on the same hole row")
    if "through" in expected:
        return _diameter(ex, rows, expected["through"])


def _diameter(ex, rows, item):
    """Only count diameter callouts attached to this row, never a same-size row elsewhere."""
    candidates = []
    for display, row in rows.values():
        if not row or row["kind"] != "diameter" or row.get("projected_diameter"):
            continue
        points = _witnesses(ex, display.GetAnnotation())
        if not any(math.dist(pt[:2], center) <= GEOMETRY_TOL for pt in points for center in item["centers"]):
            continue
        if (len(points) != 1 or not row["associative"] or not row["nominal"] or row.get("diameter_tolerance")
                or row["prefix"].strip() != item["prefix"] + "<MOD-DIAM>"
                or row["suffix"].strip() != item["suffix"].strip()
                or not all(math.isclose(value, item["diameter"], abs_tol=DIM_TOL, rel_tol=0)
                           for value in (row["value_mm"], points[0][2]))):
            raise OpFailed(f"{item['ref']}: incorrect saved row diameter or quantity")
        candidates.append(display)
    if len(candidates) != 1:
        raise OpFailed(f"{item['ref']}: missing or ambiguous saved row diameter")
    return candidates[0]


def plain_label(ex, rows, item):
    from .pitch_print import saved_label

    display = _diameter(ex, rows, item)
    if not item.get("name") or rows.get(item["name"], (None, None))[0] is not display:
        raise OpFailed(f"{item['ref']}: saved diameter changed its hole group binding")
    label = saved_label(ex, display, item["ref"], dict(item, value=item["diameter"]))
    return dict(label, name=item["name"], view=item["view"])


def register_plain(ex, row, item):
    name = drawing_dimension_id(row["name"])
    groups = ex.readback.setdefault("plain_diameters", {})
    if not name or item["ref"] in groups:
        raise OpFailed(f"{item['ref']}: missing or duplicate native hole group binding")
    groups[item["ref"]] = dict(item, name=name)


def bound_groups(recipe):
    """Use the registered centers for the current revision, including deliberate individual moves."""
    for ref, item in recipe.get("plain_diameters", {}).items():
        points = [[x, y] for name, _, x, y in recipe["centers"] if name == ref]
        if not points or len(points) != len(item["centers"]):
            raise OpFailed(f"{ref}: saved hole quantity changed")
        if not recipe.get("pitches", {}).get(ref + ".pitch", {}).get("through"):
            yield dict(item, centers=points)


def verify_master_groups(recipe, actual):
    """A visually unchanged diameter can be stale even when no center moved."""
    groups = [*bound_groups(recipe), *(p["through"] for p in recipe.get("pitches", {}).values() if "through" in p)]
    for item in groups:
        ref = item["ref"]
        masters = [hole for (name, _), hole in actual.items() if name == ref]
        if len(masters) != len(item["centers"]) or any(
                not math.isclose(hole["diameter_mm"], item["diameter"], rel_tol=0, abs_tol=GEOMETRY_TOL)
                for hole in masters):
            raise OpFailed(f"{ref}: saved hole quantity or diameter differs from its master")


def labels(ex, rows, item, ref):
    from .pitch_print import saved_label

    display = verify(ex, rows, item, ref)
    result = [saved_label(ex, rows[item["name"]][0], ref, item)]
    if through := item.get("through"):
        result.append(saved_label(ex, display, through["ref"], dict(through, value=through["diameter"])))
    return result


def registered_labels(ex, *, ordinate_labels=None, bore_checks=None):
    """Cold PDF exports have no in-memory compiler bindings. Recover them from the saved recipe."""
    from . import plate_drawing, plate_identity

    if bore_checks is not None:
        bore_checks.clear()
    # An inherited ordinate recipe must never mask the drawing's own master.
    identity = plate_identity.recover(ex)
    recipe = plate_drawing.read_recipe(ex)
    if identity and recipe and recipe.get("identity", identity) != identity:
        raise OpFailed("Conflicting plate identities on the saved drawing")
    if identity and (plan := identity.get("hole_ordinates")):
        from .hole_dimensions import verify_saved

        # Verify the original dimensions even when the caller only requests
        # native readback. PDF export also checks those exact labels on paper.
        # Older drawings store only the ordinate groups.
        saved = verify_saved(ex, {"diameters": [], "pitches": {}, **plan})
        if ordinate_labels is not None:
            ordinate_labels.extend(saved["ordinate_labels"])
        # Older records without diameter evidence must not claim a recovered
        # bore plan or borrow the previous drawing's diameter checks.
        if bore_checks is not None and (plan.get("diameters") or plan.get("through")):
            deviations, counts = [], {}
            for dim in plan.get("diameters", ()):
                spec = dim["extra"]["toleranced_diameter"]
                lower, upper = spec["deviations"]
                deviations.append(dict(ref=dim["ref"], nominal=spec["mm"], lower=lower, upper=upper))
                if spec["count"] > 1:
                    counts[dim["ref"]] = spec["count"]
            bore_checks.update(labels=saved["pitch_labels"], deviations=deviations, counts=counts)
    if not recipe or not (recipe.get("pitches") or recipe.get("plain_diameters")):
        return []
    plate_drawing.verify_current(ex, recipe, ordinate_labels=ordinate_labels)
    views = plate_drawing._views(ex, recipe)
    result = [label for ref, item in recipe.get("pitches", {}).items()
              for label in labels(ex, plate_drawing._dimensions(ex, views[item["view"]]), item, ref)]
    result.extend(plain_label(ex, plate_drawing._dimensions(ex, views[item["view"]]), item)
                  for item in bound_groups(recipe))
    return result
