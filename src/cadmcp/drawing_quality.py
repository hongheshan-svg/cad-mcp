"""Check registered drawing lengths against saved native CAD dimensions."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable

from .detailing import VIEW_AXES, DrawingPlan, vc

OVERALL_REFS = frozenset(("overall_x", "overall_y", "overall_z"))
OVERALL_BINDINGS = "CADMCP_OVERALL_DIMENSIONS"
SHEET_METAL_DIMENSION_BINDINGS = "CADMCP_SHEET_METAL_DIMENSIONS"
ASSEMBLY_FRAME_LEFT = "CADMCP_ASSEMBLY_FRAME_LEFT_MM"
_STEP_LENGTH = re.compile(r"step[0-9]+_len\Z")
_TOLERANCE_MM = 0.02


def rectangular_sheet_frame(lines, size_mm):
    """Find the near-full-page inner frame in line bounds expressed in sheet millimetres."""
    margin = .2
    width, height = size_mm
    sides, rules = [], []
    for x0, y0, x1, y1 in lines:
        if (x1 - x0 <= margin and y1 - y0 >= .8 * height
                and -margin <= y0 < .1 * height and .9 * height < y1 <= height + margin):
            sides.append((x0, y0, y1))
        if y1 - y0 <= margin and x1 - x0 >= .6 * width:
            rules.append((y0, x0, x1))
    frames = []
    for left, bottom, top in sides:
        if not margin < left <= .25 * width:
            continue
        for right, right_bottom, right_top in sides:
            if (not .75 * width <= right <= width + margin
                    or abs(right_bottom - bottom) > margin or abs(right_top - top) > margin):
                continue
            # The bottom rule sometimes extends through the binding margin to the paper edge.
            if all(any(abs(y - edge) <= margin and start <= left + margin and end >= right - margin
                       for y, start, end in rules) for edge in (bottom, top)):
                frames.append((left, bottom, right, top))
    return max(frames, default=None)


def is_audited_drawing_length(ref: object) -> bool:
    return isinstance(ref, str) and (ref in OVERALL_REFS or _STEP_LENGTH.fullmatch(ref) is not None)


def _valid_deviations(ref: str, fields: dict) -> bool:
    limits = fields.get("deviations_mm")
    nominal = fields.get("planned_mm", fields.get("value_mm"))
    return (ref in OVERALL_REFS and "plus_minus_mm" not in fields
            and type(limits) is list and len(limits) == 2
            and all(type(value) is float and math.isfinite(value) and round(value, 6) == value for value in limits)
            and _positive_length(nominal) and -nominal < limits[0] < limits[1])


def planned_drawing_lengths(plan: DrawingPlan) -> dict:
    lengths = {}
    for dim in plan.dims:
        if dim.kind != "linear" or not is_audited_drawing_length(dim.ref):
            continue
        fields = {"view": dim.view, "value_mm": dim.value}
        extra = dim.extra or {}
        if extra.get("disc_rim"):
            fields["projected_diameter"] = True
        if "plus_minus_mm" in extra:
            fields["plus_minus_mm"] = extra["plus_minus_mm"]
        if dim.ref in OVERALL_REFS and "deviations" in extra:
            limits = extra["deviations"]
            fields["deviations_mm"] = list(limits) if isinstance(limits, tuple) else limits
            if not _valid_deviations(dim.ref, fields):
                raise ValueError(f"{dim.ref}: invalid planned lower and upper deviations")
        lengths[dim.ref] = fields
    return lengths


def is_flat_dimension(ref: str) -> bool:
    return ref in {"flat_w", "flat_h"} or re.fullmatch(r"flat_bend[0-9]+", ref) is not None


def planned_sheet_metal_dimensions(plan: DrawingPlan) -> tuple[dict, dict]:
    flat, ordinates = {}, {}
    if plan.flat_pattern is not None:
        for dim in plan.dims:
            if dim.view == "flat_pattern" and dim.kind == "linear" and is_flat_dimension(dim.ref):
                flat[dim.ref] = dim.value
            elif dim.kind == "ordinate" and dim.axis in VIEW_AXES.get(dim.view, ()):
                ordinates.setdefault((dim.view, dim.axis), {})[dim.ref] = dim.value
    return flat, ordinates


def verify_saved_sheet_metal_dimensions(plan: DrawingPlan, native: dict) -> list[dict]:
    """Verify saved dimension identities and report coordinate sets by their datum axis."""
    bindings = native["sheet_metal_dimension_bindings"]
    flat, ordinates = planned_sheet_metal_dimensions(plan)
    flat_bindings = bindings["flat"]
    groups = {(group["role"], group["axis"]): group for group in bindings["ordinates"]}
    if (flat_bindings.keys() != flat.keys() or groups.keys() != ordinates.keys()
            or len(groups) != len(bindings["ordinates"])):
        raise ValueError("saved sheet-metal dimension bindings differ from the drawing plan")
    used = set()
    result = []

    def measured(view, identity, kind, ref, value):
        candidates = [row for row in native["dimensions"] if row.get("view") == view and row.get("native_id") == identity]
        key = (view, identity)
        row = candidates[0] if len(candidates) == 1 else {}
        observed = row.get("value_mm")
        if (not _valid_native_id(identity) or key in used or row.get("kind") != kind
                or row.get("associative") is not True or row.get("nominal") is not True
                or type(observed) not in (int, float) or not _near(observed, value)):
            raise ValueError(f"{ref}: expected one associative nominal {kind} dimension of {value:g} mm in {view}")
        used.add(key)
        return row

    flat_views = {row["name"] for row in native.get("flat_pattern_views", ())}
    for ref, value in flat.items():
        binding = flat_bindings[ref]
        view = binding["view"]
        datum = measured(view, binding["id"], "linear", ref, value)
        if view not in flat_views:
            raise ValueError(f"{ref}: saved dimension is outside the flat-pattern view")
        segments = [row["bend_lines"] for row in native.get("flat_bend_dimensions", ())
                    if row["name"] == datum["name"] and row["view"] == view]
        if ref.startswith("flat_bend"):
            if len(segments) != 1 or len(segments[0]) != 1 or segments[0][0] is None:
                raise ValueError(f"{ref}: saved dimension lost its native bend-line reference")
        elif segments:
            raise ValueError(f"{ref}: outer blank dimension references a bend line")
        result.append({**datum, "ref": ref, "view": "flat_pattern", "native_view": view, "planned_mm": value})

    for (role, axis), expected in ordinates.items():
        group = groups[(role, axis)]
        view, members = group["view"], group["members"]
        if members.keys() != expected.keys():
            raise ValueError(f"{role} {axis}: saved coordinate dimensions differ from the drawing plan")
        actual = [measured(view, members[ref], "ordinate", ref, value) for ref, value in expected.items()]
        result.append({"ref": f"ord:{role}.{axis}", "view": role, "native_view": view, "kind": "ordinate",
                       "coordinates_mm": sorted(row["value_mm"] for row in actual), "associative": True, "nominal": True,
                       "native_dimensions": [row["name"] for row in actual]})
    return result


def verify_saved_face_notes(planned: list[dict], saved: list[dict]) -> None:
    by_ref = {note["ref"]: note for note in saved}
    if len(by_ref) != len(saved) or by_ref.keys() != {note["ref"] for note in planned}:
        raise ValueError("saved drawing face notes differ from the drawing plan")
    for note in planned:
        actual = by_ref[note["ref"]]
        if ("".join(actual["text"].splitlines()) != "".join(note["text"].splitlines())
                or math.dist(actual["tip_mm"], note["point"]) > _TOLERANCE_MM):
            raise ValueError(f"saved face note {note['ref']} changed its text or attachment point")


def verify_saved_hole_diameters(plan: DrawingPlan, dimensions: list[dict]) -> list[dict]:
    """Check each numeric hole callout against its saved circular edge and displayed deviations."""
    measurements = []
    used = set()
    for dim in plan.dims:
        expected = (dim.extra or {}).get("toleranced_diameter")
        if expected is None:
            continue
        axes = VIEW_AXES[dim.view]
        lower, upper = expected["deviations"]
        scale_tolerance = max(0.001, expected["mm"] * 5e-6)
        candidates = []
        for row in dimensions:
            if row.get("kind") != "diameter" or row.get("view_role") != dim.view or not _usable(row):
                continue
            if abs(row["value_mm"] - expected["mm"]) > scale_tolerance:
                continue
            circles = row.get("attached_circles", ())
            if not circles or not all(
                abs(circle["diameter_mm"] - expected["mm"]) <= scale_tolerance
                and any(math.dist(tuple(vc(circle["center_mm"], axis) for axis in axes), center) <= _TOLERANCE_MM
                        for center in expected["centers"]) for circle in circles
            ):
                continue
            candidates.append(row)
        if len(candidates) != 1 or id(candidates[0]) in used:
            raise ValueError(f"{dim.ref}: 找不到唯一关联到指定孔组圆边的原生孔径尺寸（{dim.view}，Φ{expected['mm']:g}）")
        row = candidates[0]
        limits = row.get("diameter_tolerance", {})
        precision = row.get("diameter_tolerance_precision")
        if (row.get("hole_count") != expected["count"] or row.get("suffix", "").strip() != expected["suffix"].strip()
                or type(precision) is not int or not 0 <= precision <= 8
                or any(not math.isclose(limits.get(side, math.nan), target, rel_tol=1e-9, abs_tol=1e-10)
                       or not math.isclose(round(target, precision), target, rel_tol=1e-9, abs_tol=1e-10)
                       for side, target in (("lower", lower), ("upper", upper)))):
            raise ValueError(f"{dim.ref}: 原生孔径标注与规格 {dim.text} 不一致"
                             f"（回读偏差 {limits}，小数位 {precision}）")
        used.add(id(row))
        measurements.append({"ref": dim.ref, **row})
    return measurements


def verify_saved_section_floors(plan: DrawingPlan, dimensions: list[dict], *, grooves=False) -> list[dict]:
    """Match native section thickness or groove width witnesses to the current drawing."""
    label = "groove width" if grooves else "section thickness"
    measurements = []
    for dim in plan.dims:
        extra = dim.extra or {}
        if not (points := extra.get("groove_width_points" if grooves else "section_floor_points")):
            continue
        matching = [row for row in dimensions if row["ref"] == dim.ref]
        if len(matching) != 1:
            raise ValueError(f"{dim.ref}: expected one saved {label} dimension")
        row, = matching
        if (row["view_role"] != dim.view or not _usable(row)
                or (grooves and row.get("axis") != dim.axis)
                or not math.isclose(row["value_mm"], dim.value, rel_tol=0, abs_tol=.001)
                or tuple(row["witness_points_mm"]) != tuple(list(point) for point in points)
                or any(not math.isclose(actual, expected, rel_tol=0, abs_tol=.0001)
                       for actual, expected in zip(row["deviations_mm"], extra["deviations"], strict=True))):
            raise ValueError(f"{dim.ref}: saved {label}, witnesses or deviations differ from the plan")
        measurements.append(row)
    return measurements


def verify_saved_edge_distances(plan: DrawingPlan, dimensions: list[dict]) -> list[dict]:
    """Check planned projected witnesses and signed tolerances, including after archiving."""
    expected = {d.ref: d for d in plan.dims if (d.extra or {}).get("projected_edge_points")}
    if (len(dimensions) != len(expected) or {row["ref"] for row in dimensions} != set(expected)
            or len({row["id"] for row in dimensions}) != len(expected)):
        raise ValueError("missing or duplicate edge distance dimensions")
    for row in dimensions:
        dim = expected[row["ref"]]
        limits = row["deviations_mm"]
        if (not _usable(row) or row["axis"] != dim.axis or row["view_role"] != dim.view
                or row["projection"] != dim.view or row["tolerance_type"] != "symmetric"
                or row.get("midplane") != dim.extra.get("midplane")
                or not math.isclose(row["value_mm"], dim.value, rel_tol=0, abs_tol=.001)
                or row["witness_points_mm"] != [list(point) for point in dim.extra["projected_edge_points"]]
                or len(limits) != 2 or any(not math.isclose(actual, requested, rel_tol=0, abs_tol=1e-9)
                                          for actual, requested in zip(limits, dim.extra["deviations"], strict=True))):
            raise ValueError(f"{dim.ref}: saved edge distance, projected points or limits differ from the plan")
    return dimensions


def verify_saved_shaft_diameters(plan: DrawingPlan, dimensions: list[dict]) -> list[dict]:
    measurements = []
    for dim in plan.dims:
        expected = (dim.extra or {}).get("shaft_diameter_deviations")
        if expected is None:
            continue
        matching = [row for row in dimensions if row["ref"] == dim.ref]
        if len(matching) != 1:
            raise ValueError(f"{dim.ref}: expected one saved numeric shaft diameter")
        row, = matching
        if (not _usable(row) or not math.isclose(row["value_mm"], dim.value, rel_tol=0, abs_tol=.001)
                or any(not math.isclose(row["diameter_tolerance"].get(side, math.nan), limit, rel_tol=0, abs_tol=1e-9)
                       for side, limit in zip(("lower", "upper"), expected, strict=True))):
            raise ValueError(f"{dim.ref}: saved shaft diameter or deviations differ from {dim.text}")
        measurements.append(row)
    return measurements


def drawing_note_inventory(native: dict) -> list[dict]:
    """Record visible notes by authored text, retaining identity when the CAD supplies it."""
    managed = {row["id"]: control for control, row in native.get("shaft_drawing", {}).get("diameters", {}).items()}
    details = native.get("note_details")
    if details is None:
        details = [{"text": text} for text in native.get("note_texts", ())]
    notes = []
    for row in details:
        identity = row.get("id")
        target = managed.get(identity)
        note = {"id": identity, "view": row.get("view"), "sheet": row.get("sheet")}
        if target is not None:
            # The adapter independently verifies linked diameter callouts and updates their fit deviation.
            note["shaft_control"] = target
        else:
            source = row.get("symbolic_text") or row["text"]
            note["text"] = source.replace("\r\n", "\n").replace("\r", "\n")
        notes.append(note)
    return notes


def verify_drawing_notes(original: list[dict], saved: list[dict]) -> None:
    def count(rows):
        return Counter(tuple(sorted(row.items())) for row in rows)

    if count(original) != count(saved):
        raise ValueError("original native drawing notes changed after the model revision")


def drawing_bom_inventory(native: dict, plan: DrawingPlan, *, required: bool = False) -> dict | None:
    """Read the BOM and occurrence-linked balloons reported by the saved drawing."""
    if plan.model_kind != "assembly":
        return None
    bom = native.get("native_bom")
    if bom is None and not required:
        return None
    if not isinstance(bom, dict):
        raise ValueError("missing native assembly drawing BOM evidence")
    if "tables" in bom:
        row_count = max((len(table["cells"]) - 1 for table in bom["tables"]), default=0)
    else:
        row_count = len(bom["rows"])
    balloons = bom["balloons"]
    if row_count < len(plan.bom):
        raise ValueError("native BOM does not cover the planned rows")
    if len(balloons) < len(plan.balloons) or any(not (row.get("instance") or row.get("occurrences")) for row in balloons):
        raise ValueError("native BOM balloons do not cover the planned occurrences or have lost an attachment")
    return bom


def revised_native_print_views(original: dict, saved: dict, *, preserve_outlines: bool = False) -> list[dict]:
    """Use the saved view outlines as print regions while retaining the original view identities."""
    before = {row["name"].casefold(): row["name"] for row in original["views"]}
    after = {row["name"].casefold(): row["name"] for row in saved["views"]}
    if before.keys() != after.keys():
        missing = sorted(before[key] for key in before.keys() - after.keys())
        added = sorted(after[key] for key in after.keys() - before.keys())
        raise ValueError(f"native drawing views changed: missing {missing}, added {added}")
    if preserve_outlines:
        outlines = {row["name"].casefold(): row["outline_mm"] for row in original["views"]}
        for row in saved["views"]:
            if any(abs(a - b) > _TOLERANCE_MM for a, b in zip(outlines[row["name"].casefold()], row["outline_mm"], strict=True)):
                raise ValueError(f"native outline of view {row['name']!r} changed while publishing")
    regions = []
    for row in saved["views"]:
        left, bottom, right, top = row["outline_mm"]
        regions.append({"type": row["name"], "origin_on_sheet": [(left + right) / 2, (bottom + top) / 2],
                        "size_mm": [right - left, top - bottom]})
    return regions


def verify_drawing_length_measurements(planned: dict, measurements: list[dict]) -> None:
    if not planned or not isinstance(measurements, list) or len(measurements) != len(planned):
        raise ValueError("native dimension measurements do not cover the planned lengths")
    seen, identities, saved_ids = set(), set(), set()
    for row in measurements:
        ref = row.get("ref")
        requirement = planned.get(ref, {})
        nominal, actual = row.get("planned_mm"), row.get("measured_mm")
        name, view = row.get("native_name"), row.get("native_view")
        location = row.get("planned_view")
        native_id = row.get("native_id")
        if (not is_audited_drawing_length(ref) or ref in seen or not _positive_length(nominal) or not _positive_length(actual)
                or not all(isinstance(text, str) and text.strip() for text in (name, view, location))
                or requirement != {"view": location, "value_mm": nominal,
                                   **{k: row[k] for k in ("plus_minus_mm", "deviations_mm", "projected_diameter") if k in row}}
                or "projected_diameter" in row and (row["projected_diameter"] is not True or native_id is None)
                or "deviations_mm" in row and (native_id is None or not _valid_deviations(ref, row)
                                                or not _valid_deviations(ref, requirement))
                or "plus_minus_mm" in row and (native_id is None or not _positive_length(row["plus_minus_mm"]))
                or "native_id" in row and not _valid_native_id(native_id)
                or "attachment_targets" in row and not _valid_targets(row["attachment_targets"])
                or row.get("native_binding") is not True or not _near(actual, nominal)):
            raise ValueError(f"invalid or unbound native length measurement for {ref}")
        key = view.casefold(), name.casefold()
        id_key = view.casefold(), native_id
        if key in identities or native_id is not None and id_key in saved_ids:
            raise ValueError(f"native dimension {name!r} appears more than once in the verified lengths")
        seen.add(ref)
        identities.add(key)
        if native_id is not None:
            saved_ids.add(id_key)


def native_drawing_lengths(expected: dict, dimensions: list[dict], *, overall_bindings: dict | None = None) -> list[dict]:
    """Match one visible, associative, non-overridden native dimension per planned length."""
    if not expected:
        raise ValueError("drawing plan has no overall dimensions or shaft segment lengths to check")
    if not isinstance(dimensions, list):
        raise ValueError("CAD did not return measurable native drawing dimensions")

    identities = set()
    named = {}
    unnamed = []
    for row in dimensions:
        if row.get("kind") != "linear":
            continue
        name, view = row.get("name"), row.get("view")
        if not isinstance(name, str) or not isinstance(view, str) or not name.strip() or not view.strip():
            continue
        identity = (row.get("sheet", 1), view.casefold(), name.casefold())
        if identity in identities:
            raise ValueError(f"duplicate native drawing dimension {name!r} in view {view!r}")
        identities.add(identity)
        symbol = name.split("@", 1)[0].casefold()
        binding = row.get("ref") or (symbol if symbol in expected else None)
        if binding in expected:
            named.setdefault(binding, []).append(row)
        elif not binding and _usable(row):
            unnamed.append(row)

    matched = {}
    used = set()
    saved_ids = {}
    if any(d.get("projected_diameter") for d in expected.values()) and overall_bindings is None:
        raise ValueError("projected diameter requires saved overall dimension bindings")
    if overall_bindings is not None:
        refs = expected.keys() & OVERALL_REFS
        if not isinstance(overall_bindings, dict) or overall_bindings.keys() != refs:
            raise ValueError("saved overall dimension bindings do not cover the drawing plan")
        for ref, binding in overall_bindings.items():
            if (not isinstance(binding, dict) or binding.get("role") != expected[ref]["view"]
                    or not isinstance(view := binding.get("view"), str) or not view
                    or not _valid_native_id(native_id := binding.get("id"))):
                raise ValueError(f"invalid saved native binding for {ref}")
            diameter = expected[ref].get("projected_diameter") is True
            candidates = [row for row in dimensions if row.get("drawing_owned", True) is True
                          and str(row.get("view", "")).casefold() == view.casefold()
                          and type(row.get("native_id", row.get("id"))) is type(native_id)
                          and row.get("native_id", row.get("id")) == native_id]
            value = expected[ref]["value_mm"]
            if (len(candidates) != 1 or not candidates[0].get("name") or id(candidates[0]) in used
                    or candidates[0].get("kind") != ("diameter" if diameter else "linear")
                    or (diameter and candidates[0].get("projected_diameter") is not True)
                    or not _usable(candidates[0]) or not _near(candidates[0]["value_mm"], value)):
                raise ValueError(f"{ref} lost its original associative nominal dimension of {value:g} mm in {view}")
            matched[ref] = candidates[0]
            used.add(id(candidates[0]))
            saved_ids[ref] = native_id

    bound_refs = set(matched)
    for ref, candidates in named.items():
        if ref in bound_refs:
            continue
        value = expected[ref]["value_mm"]
        if (len(candidates) != 1 or id(candidates[0]) in used
                or not _usable(candidates[0]) or not _near(candidates[0]["value_mm"], value)):
            raise ValueError(f"{ref} needs an associative nominal dimension of {value:g} mm, measured {candidates}")
        candidate = candidates[0]
        matched[ref] = candidate
        used.add(id(candidate))
        bound_refs.add(ref)
        native_id = candidate.get("native_id")
        if native_id is None and candidate.get("drawing_owned") is True:
            native_id = candidate.get("id")
        if _valid_native_id(native_id):
            saved_ids[ref] = native_id

    # Sorting the unlabelled candidates and fixed-width tolerance intervals keeps
    # equal or nearly equal lengths from consuming a dimension needed later.
    remaining = iter(sorted((row for row in unnamed if id(row) not in used), key=lambda row: row["value_mm"]))
    unbound = [(dim["value_mm"], ref) for ref, dim in expected.items() if ref not in matched]
    for value, ref in sorted(unbound, key=lambda pair: pair[0]):
        candidate = next((row for row in remaining if row["value_mm"] >= value - _TOLERANCE_MM), None)
        if candidate is None or not _near(candidate["value_mm"], value):
            raise ValueError(f"{ref} requires a distinct associative nominal dimension of {value:g} mm")
        matched[ref] = candidate

    for ref, dim in expected.items():
        if "deviations_mm" in dim or ref in OVERALL_REFS and "deviations_mm" in matched[ref]:
            if (ref not in saved_ids or not _valid_deviations(ref, dim) or not _valid_deviations(ref, matched[ref])
                    or matched[ref]["deviations_mm"] != dim["deviations_mm"]):
                raise ValueError(f"{ref} lost or changed its native lower and upper deviations or display precision")
        if "plus_minus_mm" in dim and (ref not in saved_ids or not _positive_length(matched[ref].get("plus_minus_mm"))
                                       or matched[ref]["plus_minus_mm"] != dim["plus_minus_mm"]):
            raise ValueError(f"{ref} lost its native symmetric tolerance or display precision")
    return [{"ref": ref, "planned_view": dim["view"], "planned_mm": dim["value_mm"], "native_name": matched[ref]["name"],
             **({"projected_diameter": True} if dim.get("projected_diameter") else {}),
             **({"plus_minus_mm": matched[ref]["plus_minus_mm"]} if "plus_minus_mm" in dim else {}),
             **({"deviations_mm": matched[ref]["deviations_mm"].copy()} if "deviations_mm" in dim else {}),
             "native_view": matched[ref]["view"], "measured_mm": matched[ref]["value_mm"], "native_binding": ref in bound_refs,
             **({"native_id": saved_ids[ref]} if ref in saved_ids else {}),
             **({"attachment_targets": sorted(targets)} if (targets := matched[ref].get("attachment_targets")) else {})}
            for ref, dim in expected.items()]


def verify_drawing_length_bindings(planned: dict, original: list[dict], observed: list[dict], *,
                                   original_plan: dict | None = None,
                                   match_targets: Callable[[dict[str, tuple[list[str], list[str]]]], set[str]] | None = None) -> list[dict]:
    """Compare two verified readbacks by native view and dimension identity."""
    if original_plan is not None and original_plan.keys() != planned.keys():
        raise ValueError("the revised drawing plans different native dimensions")
    verify_drawing_length_measurements(planned if original_plan is None else original_plan, original)
    verify_drawing_length_measurements(planned, observed)
    before = {row["ref"]: row for row in original}
    changed = {}
    for row in observed:
        ref = row["ref"]
        expected = before[ref]
        same_identity = (row.get("native_id") == expected["native_id"] if "native_id" in expected else
                         row["native_name"].casefold() == expected["native_name"].casefold())
        if row["native_view"].casefold() != expected["native_view"].casefold() or not same_identity:
            raise ValueError(f"{ref} changed its native dimension binding or view")
        if targets := expected.get("attachment_targets"):
            attachments = row.get("attachment_targets", [])
            if len(targets) != len(attachments):
                raise ValueError(f"{ref} lost or changed its native dimension attachments")
            if targets != attachments:
                changed[ref] = (targets, attachments)
    if not changed:
        return observed
    equivalent = match_targets(changed) if match_targets is not None else set()
    if unmatched := changed.keys() - equivalent:
        raise ValueError(f"{', '.join(sorted(unmatched))} changed native dimension attachments")
    # Retain the already verified portable tokens when the CAD identifies the same entities.
    return [{**row, "attachment_targets": changed[row["ref"]][0]} if row["ref"] in changed else row for row in observed]


def verify_relocated_dimension_evidence(original: dict, observed: dict, digests: dict) -> None:
    if original.keys() != observed.keys():
        raise ValueError("relocated drawing dimension verification inventory differs from the archive")
    for drawing, expected in original.items():
        proof = observed[drawing]
        unchanged = ("planned_lengths", "pdf_sha256", "spec_sha256", "external_native_sha256")
        if (any(proof[key] != expected[key] for key in unchanged)
                or proof.get("working") != expected.get("working")
                or proof["native_sha256"] != {name: digests[name] for name in expected["native_sha256"]}):
            raise ValueError(f"relocated dimension proof differs from the archived drawing or its inputs for {drawing}")
        verify_drawing_length_bindings(proof["planned_lengths"], expected["measurements"], proof["measurements"],
                                       original_plan=expected["planned_lengths"])


def _valid_native_id(value):
    return (type(value) is int and value >= 0) or (isinstance(value, str) and bool(value.strip()))


def _valid_targets(value):
    return isinstance(value, list) and bool(value) and all(isinstance(target, str) and target.strip() for target in value) and value == sorted(value)


def _usable(row):
    return row.get("associative") is True and row.get("nominal") is True and _positive_length(row.get("value_mm"))


def _positive_length(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _near(actual, expected):
    return math.isclose(actual, expected, rel_tol=0, abs_tol=_TOLERANCE_MM)


def verify_pair_sheet_extents(capture, drawing):
    """Cross-check three saved dimensions against independent placed-body extremes."""

    files = {r["file"] for r in capture["pair_tree"].values()}
    if (capture.get("ok") is not True or drawing.get("ok") is not True
            or len(capture["pair_tree"]) != 2 or len(files) != 2
            or set(capture["references"]) != files or set(capture["native_sha256"]) != files | {capture["file"]}
            or any(drawing["native_sha256"].get(path) != digest
                   for path, digest in capture["native_sha256"].items())):
        raise ValueError("drawing and interference measurement use different native sources")
    limits = [r["extrema_mm"] for r in capture["pair_tree"].values()]
    if any(len(row) != 6 or not all(math.isfinite(x) for x in row)
           or any(row[i] >= row[i+1] for i in (0, 2, 4)) for row in limits):
        raise ValueError("invalid placed-body limits")
    result = {}
    for axis, i in zip("xyz", (0, 2, 4)):
        span = max(row[i+1] for row in limits)-min(row[i] for row in limits)
        dims = [d for d in drawing["dimensions"] if d["ref"] == "overall_"+axis]
        if (len(dims) != 1 or dims[0].get("native_binding") is not True
                or not all(_near(dims[0][key], span) for key in ("planned_mm", "measured_mm"))):
            raise ValueError(f"saved overall {axis} differs from assembly extremes or is unbound")
        result[axis] = span
    return result
