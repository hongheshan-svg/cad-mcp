"""Check that annotations retained their native drawing references."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from math import isclose, isfinite

_PRECISION_CONTENT = {"gtol": "tolerance_frame", "datum": "datum_tag", "surface_finish": "surface_finish"}
_RA_TEXT = re.compile(r"\s*(?:Ra\s*)?([0-9]+(?:[.,][0-9]+)?(?:[eE][+-]?[0-9]+)?)(?:\s*(?:µm|μm|um))?\s*")


def annotation_index(items: list[dict]) -> dict[tuple, dict]:
    if not isinstance(items, list):
        raise ValueError("invalid drawing annotation inventory")
    result = {}
    for item in items:
        if (not isinstance(item, dict) or item.get("kind") not in {"dimension", "note", *_PRECISION_CONTENT}
                or any(type(item.get(field)) is not int for field in ("sheet", "references"))
                or item["sheet"] < 1 or item["references"] < 0
                or type(item.get("dangling")) is not bool):
            raise ValueError(f"invalid drawing annotation reference record: {item!r}")
        native_id = item.get("id")
        if isinstance(native_id, str) and native_id and isinstance(item.get("view"), str) and item["view"]:
            key = (item["kind"], item["sheet"], item["view"].casefold(), native_id.casefold())
        elif type(native_id) is int and native_id >= 0:
            key = (item["kind"], item["sheet"], native_id)
        else:
            raise ValueError(f"invalid drawing annotation identity: {item!r}")
        if item["kind"] == "dimension" and type(native_id) is int:
            if (not isinstance(item.get("owner"), str) or not item["owner"]
                    or any(type(item.get(field)) is not int for field in ("owner_type", "dimension_type", "view_id"))):
                raise ValueError(f"invalid drawing dimension identity: {item!r}")
            key += (item["owner"].casefold(), item["owner_type"], item["dimension_type"], item["view_id"])
        if item["kind"] == "datum" and type(native_id) is int:
            if not isinstance(item.get("owner"), str) or not item["owner"] or type(item.get("view_id")) is not int:
                raise ValueError(f"invalid drawing datum tag identity: {item!r}")
            key += (item["owner"].casefold(), item["view_id"])
        if item["kind"] in _PRECISION_CONTENT and (not isinstance(item.get("content"), dict) or not item["content"]):
            raise ValueError(f"invalid native precision annotation content: {item!r}")
        if "targets" in item and (not isinstance(item["targets"], list) or len(item["targets"]) != item["references"]
                                  or any(target is not None and (not isinstance(target, str) or not target) for target in item["targets"])):
            raise ValueError(f"invalid drawing attachment identities: {item!r}")
        if key in result and result[key] != item:
            raise ValueError(f"conflicting drawing annotation identity: {key!r}")
        result[key] = item
    return result


def planned_tolerance_frames(plan) -> list[dict]:
    frames = []
    for dim in plan.dims:
        if dim.kind == "gtol":
            _, zone, *datums = dim.extra["cells"]
            frames.append({"type": dim.ref.split(":", 1)[1].split("@", 1)[0], "value_mm": dim.value,
                           "diameter": zone.startswith("Φ"), "datums": datums,
                           "attached": dim.extra.get("attach") != "callout"})
    return frames


def _valid_tolerance(frame) -> bool:
    return (isinstance(frame, dict) and isinstance(frame.get("type"), str) and bool(frame["type"])
            and type(frame.get("value_mm")) in (float, int) and isfinite(frame["value_mm"]) and frame["value_mm"] > 0
            and type(frame.get("diameter")) is bool and isinstance(frame.get("datums"), list)
            and all(isinstance(datum, str) and datum for datum in frame["datums"]))


def verify_tolerance_frames(expected: list[dict], rows: list[dict]) -> None:
    """Match the expected frame multiset against independent native measurements."""
    if not isinstance(expected, list) or not all(_valid_tolerance(frame) and type(frame.get("attached")) is bool for frame in expected):
        raise ValueError("invalid planned native tolerance frames")
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError(f"wrong number of visible native tolerance frames, expected {len(expected)}")
    current = annotation_index(rows)
    if len(current) != len(rows):
        raise ValueError("duplicate native tolerance frame identity")
    remaining = []
    for row in current.values():
        measured = row.get("tolerance")
        if row["kind"] != "gtol" or row["dangling"] or not _valid_tolerance(measured):
            raise ValueError(f"missing or unresolved native tolerance measurement: {row}")
        remaining.append({**measured, "attached": row["references"] > 0})
    for desired in expected:
        match = next((index for index, row in enumerate(remaining)
                      if all(row[key] == desired[key] for key in ("type", "diameter", "datums", "attached"))
                      and isclose(row["value_mm"], desired["value_mm"], rel_tol=1e-9, abs_tol=1e-8)), None)
        if match is None:
            raise ValueError(f"native tolerance frame differs from the specification: expected {desired}, read {remaining}")
        remaining.pop(match)


def verify_datum_tags(expected: list[str], rows: list[dict], frames: list[dict]) -> None:
    """Require visible native datum tags with the planned labels and a live attachment."""
    if not isinstance(expected, list) or any(not isinstance(label, str) or not label for label in expected):
        raise ValueError("invalid planned drawing datum labels")
    inventory = annotation_index(rows)
    labels = []
    for row in inventory.values():
        label = row.get("content", {}).get("label")
        if (row["kind"] != "datum" or not isinstance(label, str) or not label
                or row["references"] < 1 or row["dangling"]):
            raise ValueError(f"missing or unresolved native datum attachment: {row}")
        labels.append(label)
    if len(inventory) != len(rows) or sorted(labels) != sorted(expected):
        raise ValueError(f"native datum labels differ from the specification: expected {expected}, read {labels}")
    missing = {label for frame in frames for label in frame["datums"]} - set(labels)
    if missing:
        raise ValueError(f"native tolerance frames refer to datum tags absent from the drawing: {sorted(missing)}")


def roughness_um(text: str) -> float | None:
    match = _RA_TEXT.fullmatch(text) if isinstance(text, str) else None
    value = float(match[1].replace(",", ".")) if match else 0.0
    return value if isfinite(value) and value > 0 else None


def planned_general_surface_finish(plan) -> dict | None:
    if plan.model_kind != "part":
        return None
    text = plan.title_block.get("surface_finish")
    value = roughness_um(text)
    if text in ("cast", "asis") or value is not None:
        return {"ra_um": value, "attached": False, "scope": "general",
                "material_removal": "prohibited" if value is None else "unspecified"}
    return None


def planned_surface_finishes(plan, *, include_general=False) -> list[dict]:
    rows = [{"ra_um": dim.value, "attached": dim.extra.get("sheet_at") is not None
             and not (dim.extra.get("leader_pts") or dim.extra.get("rot") or plan.layout == "gear" and dim.extra.get("ext_pts"))}
            for dim in plan.dims if dim.kind == "roughness" and dim.extra and "sheet_pos" in dim.extra]
    if include_general and (general := planned_general_surface_finish(plan)):
        rows.append(general)
    return rows


def verify_saved_pocket_floor_finishes(plan, rows: list[dict]) -> list[dict]:
    """Require the saved, verified section surface finish for each specified floor."""
    measurements = []
    for dim in plan.dims:
        if not (point := (dim.extra or {}).get("pocket_floor_point")):
            continue
        matching = [row for row in rows if row["ref"] == dim.ref]
        if len(matching) != 1:
            raise ValueError(f"{dim.ref}: expected one saved surface finish on the pocket floor")
        row, = matching
        if (tuple(row["floor_point_mm"]) != tuple(point) or not isclose(row["ra_um"], dim.value, abs_tol=1e-9)):
            raise ValueError(f"{dim.ref}: saved surface finish or pocket floor location differs from the plan")
        measurements.append(row)
    return measurements


def verify_surface_finishes(expected: list[dict], rows: list[dict]) -> None:
    def valid(item):
        if not isinstance(item, dict) or type(item.get("attached")) is not bool:
            return False
        value = item.get("ra_um")
        numeric = type(value) in (int, float) and isfinite(value) and value > 0
        if item.get("scope") == "general":
            return not item["attached"] and (
                numeric and item.get("material_removal") == "unspecified"
                or "ra_um" in item and value is None and item.get("material_removal") == "prohibited")
        return numeric and "scope" not in item and "material_removal" not in item

    if not isinstance(expected, list) or not all(valid(item) for item in expected):
        raise ValueError("invalid planned surface finish annotations")
    inventory = annotation_index(rows)
    remaining = []
    for row in inventory.values():
        content = row.get("content", {})
        raw = content.get("roughness_text")
        actual = {"ra_um": roughness_um(raw), "attached": row["references"] > 0}
        if content.get("scope") == "general":
            if type(content.get("leaders")) is not int or content["leaders"]:
                raise ValueError(f"general surface finish has an invalid leader state: {row}")
            actual.update(scope="general", material_removal=content.get("material_removal"))
        if (row["kind"] != "surface_finish" or row["dangling"] or not valid(actual)
                or actual["ra_um"] is None and raw != ""):
            raise ValueError(f"missing or unresolved native surface finish measurement: {row}")
        remaining.append(actual)
    if len(inventory) != len(rows) or len(remaining) != len(expected):
        raise ValueError(f"wrong number of visible native surface finishes, expected {len(expected)}")

    def matches(actual, wanted):
        if any(actual.get(key) != wanted.get(key) for key in ("attached", "scope", "material_removal")):
            return False
        a, b = actual["ra_um"], wanted["ra_um"]
        return a == b if a is None or b is None else isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)

    for wanted in expected:
        index = next((i for i, actual in enumerate(remaining) if matches(actual, wanted)), None)
        if index is None:
            raise ValueError(f"native surface finish differs from the specification: expected {wanted}, read {remaining}")
        remaining.pop(index)


def precision_annotations(result: dict, *, frames: str = "tolerance_frames", baseline: list[dict] | None = None) -> list[dict]:
    rows = [*result[frames], *result.get("datum_tags", ()), *result.get("surface_finishes", ())]
    if baseline is None:
        return rows
    kinds = {"gtol", *(row["kind"] for row in baseline)}
    return [row for row in rows if row["kind"] in kinds]


def identified_annotation_targets(rows: Iterable[dict]) -> int:
    return sum(target is not None for row in rows for target in row.get("targets", ()))


def compare_annotation_targets(before: list, after: list, same_target: Callable[[str, str], bool | None]) -> tuple[int, str | None]:
    remaining = after.copy()
    checked = 0
    for target in before:
        if target is None:
            continue
        matches = [same_target(target, other) if other is not None else None for other in remaining]
        if True not in matches:
            reason = "reference_identity_unverified" if None in matches else "reference_retargeted"
            return checked, reason
        remaining.pop(matches.index(True))
        checked += 1
    return checked, None


def annotation_reference_report(items: list[dict] | None, baseline: list[dict] | None = None,
                                *, same_target: Callable[[str, str], bool | None] = str.__eq__) -> dict:
    if items is None:
        if baseline is not None:
            raise ValueError("drawing annotation reference readback became unavailable after regeneration")
        return {"annotation_references_checked": False}

    current = annotation_index(items)
    previous = annotation_index(baseline) if baseline is not None else {}
    issues = {key: {**row, "reason": "unresolved_reference"} for key, row in current.items() if row["dangling"]}
    targets_verified = 0
    for key, row in previous.items():
        after = current.get(key)
        if after is None:
            issues[key] = {**row, "reason": "annotation_missing"}
        elif key in issues:
            continue
        elif row["kind"] in _PRECISION_CONTENT and after["content"] != row["content"]:
            issues[key] = {**after, "reason": f"{_PRECISION_CONTENT[row['kind']]}_changed", "previous_content": row["content"]}
        elif after["references"] < row["references"]:
            issues[key] = {**after, "reason": "reference_lost", "previous_references": row["references"]}
        elif row["kind"] in _PRECISION_CONTENT and after["references"] > row["references"]:
            issues[key] = {**after, "reason": "reference_added", "previous_references": row["references"]}
        elif any(row.get("targets", ())):
            checked, issue = compare_annotation_targets(row["targets"], after.get("targets", [None] * after["references"]), same_target)
            targets_verified += checked
            if issue:
                issues[key] = {**after, "reason": issue, "previous_targets": row["targets"]}
    if baseline is not None:
        for key, row in current.items():
            if row["kind"] in _PRECISION_CONTENT and key not in previous and key not in issues:
                issues[key] = {**row, "reason": f"{_PRECISION_CONTENT[row['kind']]}_added"}
    relevant = current if baseline is None else previous
    reference_count = sum(row["references"] for row in relevant.values())
    return {"annotation_references_checked": True, "annotation_references_compared": baseline is not None,
            "displayed_dimensions": sum(row["kind"] == "dimension" for row in current.values()),
            "attached_notes": sum(row["kind"] == "note" for row in current.values()),
            "tolerance_frames_checked": sum(row["kind"] == "gtol" for row in current.values()),
            "annotation_targets_verified": targets_verified,
            "annotation_targets_unverified": reference_count - targets_verified if baseline is not None else
            reference_count - identified_annotation_targets(current.values()),
            "dangling": len(issues), "dangling_details": list(issues.values())}
