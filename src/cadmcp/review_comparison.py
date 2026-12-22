"""Compare the evidence in two review packages from the same change session."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
import re
import shutil
from collections.abc import Callable, Hashable
from pathlib import Path

from .changeset import _sha256


_SW_PROPERTY_LINK = re.compile(r'\$(PRPSHEET|PRPMODEL|PRPVIEW|PRP):"([^"\r\n]+)"')
_SW_LAST_SAVED = {"sw-last saved date", "sw-上次保存的日期(last saved date)"}


def _region_inventory(assembly):
    """Compare disconnected solids separately. Never infer location from pair totals."""
    check = assembly.get("interference") or {}
    if not isinstance(check, dict) or check.get("file", assembly["file"]) != assembly["file"]:
        return None
    rows = check.get("interferences")
    if (check.get("status") != "verified" or check.get("method") != "exact" or check.get("ok") is not True
            or check.get("partial_occurrence_paths") or check.get("unconfirmed_interferences")
            or not isinstance(rows, list) or type(check.get("count")) is not int or len(rows) != check["count"]):
        return None
    inventory = Counter()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("location"), dict):
            return None
        location = row["location"]
        center, bounds = location.get("centroid_mm"), location.get("body_box_mm")
        volume = row.get("volume_mm3")
        names, paths = row.get("components"), row.get("component_paths")
        if (not isinstance(names, list) or len(names) != 2
                or not all(isinstance(n, str) and n.strip() for n in names)
                or not isinstance(center, list) or len(center) != 3
                or not isinstance(bounds, list) or len(bounds) != 6
                or any(type(n) not in (float, int) or not math.isfinite(n) for n in [volume, *center, *bounds])
                or volume <= 0 or any(lo >= hi or not lo <= c <= hi
                                      for lo, c, hi in zip(bounds[:3], center, bounds[3:], strict=True))):
            return None
        if paths is None:
            if names[0] == names[1]:
                return None
            paths = [[], []]
        elif (not isinstance(paths, list) or len(paths) != 2 or paths[0] == paths[1]
              or any(not isinstance(p, list) or not p or any(type(k) is not int or k < 0 for k in p) for p in paths)):
            return None
        members = tuple(sorted((name, tuple(path)) for name, path in zip(names, paths, strict=True)))
        # Match the precision of review coordinates. This is not a manufacturing tolerance.
        inventory[members, tuple(round(n, 6) for n in [volume, *center, *bounds])] += 1
    return inventory


def compare_assembly_interferences(before: dict, after: dict, document_key: Callable[[str], Hashable]) -> list[dict]:
    """Compare scoped measurements; missing assemblies may just be outside the selected scope."""
    def index(report):
        rows = report.get("assemblies", ())
        result = {document_key(row["file"]): row for row in rows}
        if len(result) != len(rows):
            raise ValueError("duplicate assembly identity in the review evidence")
        return result

    def config(assembly):
        values = set()
        for bom in assembly.get("boms", ()):
            if bom.get("status") == "verified" and bom.get("source") == "cad":
                value = bom.get("configuration")
                if not isinstance(value, str) or not value.strip():
                    return None
                values.add(value)
        return next(iter(values)) if len(values) == 1 else None

    def regions(diff):
        return [{"components": [n for n, _ in members], "component_paths": [list(p) for _, p in members],
                 "volume_mm3": values[0], "centroid_mm": list(values[1:4]), "body_box_mm": list(values[4:]),
                 "count": quantity} for (members, values), quantity in sorted(diff.items())]

    prior, current = index(before), index(after)
    result = []
    for key in dict.fromkeys([*prior, *current]):
        old, new = prior.get(key, {}), current.get(key, {})
        a, b = config(old), config(new)
        row = {"name": (new or old)["name"], "before_configuration": a, "after_configuration": b}
        result.append(row)
        if not old or not new:
            row["status"] = "outside_scope"
        elif not a or not b or a != b:
            row["status"] = "configuration_unverified" if not a or not b else "configuration_changed"
        else:
            first, second = _region_inventory(old), _region_inventory(new)
            if first is None or second is None:
                row["status"] = "unavailable"
            else:
                row.update(status="matched" if first == second else "changed",
                           matched_count=(first & second).total(),
                           before_only=regions(first - second), after_only=regions(second - first))
    return result


def compare_reviews(before: dict, after: dict, document_key: Callable[[str], Hashable]) -> list[dict]:
    def drawings(report):
        rows = {document_key(row["file"]): row for row in report["drawings"]}
        if len(rows) != len(report["drawings"]):
            raise ValueError("duplicate drawing identity in the review evidence")
        return rows

    def pdf(row, prefix=""):
        artifact = row.get("pdf", {})
        return prefix + artifact["file"] if artifact.get("status") == "verified" else None

    def drawing_hash(row):
        return row.get("native", {}).get("native_sha256", {}).get(row.get("file"))

    prior, current = drawings(before), drawings(after)
    before_boms, after_boms = (_drawing_boms(report, document_key) for report in (before, after))
    result = []
    for key in dict.fromkeys([*current, *prior]):
        old, new = prior.get(key, {}), current.get(key, {})
        compared = {"name": (new or old)["name"], "before_pdf": pdf(old, "baseline/"), "after_pdf": pdf(new),
                    "before_native_status": old.get("native", {}).get("status"),
                    "after_native_status": new.get("native", {}).get("status"), "changes": [], "unavailable": []}
        if not old or not new:
            compared["status"] = "added" if new else "removed"
        else:
            compared["status"] = "matched"
            former, latest = old["native"], new["native"]
            # Older registered reviews contain only authored notes. Compare those on both sides
            # when the baseline predates evaluated-text capture, so links don't appear as changes.
            same_basis = old["basis"] == new["basis"]
            raw_details = former.get("note_details"), latest.get("note_details")
            use_details = all(notes is not None for notes in raw_details)
            saw_link_readback = any("symbolic_text" in note for notes in raw_details for note in (notes or ()))
            compare_links = same_basis and use_details and all(
                isinstance(note.get("symbolic_text"), str) for notes in raw_details for note in (notes or ()))
            if saw_link_readback:
                compared["note_property_links_available"] = compare_links
            before_notes = _notes(_note_source(former, use_details), compare_links)
            after_notes = _notes(_note_source(latest, use_details), compare_links)
            inventories = (("dimension", _dimensions(former), _dimensions(latest)),
                           ("note", before_notes, after_notes))
            for kind, first, second in inventories:
                if first is None or second is None or not same_basis:
                    compared["unavailable"].append(kind)
                else:
                    compared["changes"].extend(_compare_inventory(kind, first, second))
            sheet_before, sheet_after = (report.get("sheet_metal_dimensions") for report in (former, latest))
            if sheet_before is not None and sheet_after is not None and same_basis:
                compared["changes"].extend(_compare_inventory("sheet_metal_dimension", _dimension_rows(sheet_before),
                                                               _dimension_rows(sheet_after)))
            elif sheet_before is not None or sheet_after is not None:
                compared["unavailable"].append("sheet_metal_dimension")
            old_bom, new_bom = before_boms.get(key), after_boms.get(key)
            if old_bom is not None and new_bom is not None:
                compared["bom_compared"] = True
                old_source, old_rows = old_bom
                new_source, new_rows = new_bom
                if old_source != new_source:
                    compared["changes"].append({"kind": "bom_configuration", "sheet": None, "view": None, "id": None,
                                                "before": old_source, "after": new_source})
                compared["changes"].extend(_compare_inventory("bom", old_rows, new_rows))
            elif key in before_boms or key in after_boms:
                compared["unavailable"].append("bom")
            old_sha, new_sha = drawing_hash(old), drawing_hash(new)
            if old_sha and new_sha:
                compared["native_file_changed"] = old_sha != new_sha
        result.append(compared)
    return result


def _drawing_boms(report: dict, document_key: Callable[[str], Hashable]) -> dict:
    """Index top-level BOMs reconciled against the drawing and the saved assembly."""
    by_drawing = {}
    fields = ("item", "qty", "title", "material", "file", "displayed_label")
    for assembly in report.get("assemblies", ()):
        for bom in assembly.get("boms", ()):
            drawing = bom.get("drawing")
            if not drawing:
                continue
            key = document_key(drawing)
            if key in by_drawing:
                raise ValueError("duplicate assembly BOM for a drawing in the review evidence")
            verified = bom.get("drawing_bom_verification")
            if bom["status"] != "verified" or bom.get("source") != "cad" or not verified:
                by_drawing[key] = None
                continue
            if document_key(verified["file"]) != key:
                raise ValueError("assembly BOM verification refers to a different drawing")
            source = {"assembly": assembly["file"], "configuration": bom.get("configuration")}
            rows = [((None, None, row["part_no"]), {field: row.get(field) for field in fields})
                    for row in verified["rows"]]
            by_drawing[key] = source, rows
    return by_drawing


def _dimensions(native: dict) -> list[tuple] | None:
    dimensions = native.get("dimensions")
    if dimensions is None:
        return None
    shaft_diameters = [{"diameter_tolerance_precision": row["precision"], **row}
                      for row in native.get("shaft_diameter_tolerances", ())]
    section_floors = native.get("section_floor_dimensions", ())
    return _dimension_rows([*dimensions, *native.get("hole_diameters", ()), *shaft_diameters, *section_floors,
                            *native.get("groove_width_dimensions", ()), *native.get("edge_distances", ()),
                            *native.get("shaft_bore_depths", ())])


def _dimension_rows(dimensions: list[dict]) -> list[tuple]:
    result = []
    for dim in dimensions:
        identity = dim.get("ref") or dim.get("native_id") or dim.get("name")
        location = dim.get("sheet"), dim.get("view", dim.get("native_view")), identity
        readings = {key: dim[key] for key in ("kind", "value_mm", "value_deg", "measured_mm", "planned_mm", "associative",
                                             "nominal", "prefix", "suffix", "hole_count", "nominal_precision",
                                             "diameter_tolerance_precision", "tolerance_precision", "tolerance_type") if key in dim}
        for key in ("value_mm", "value_deg", "measured_mm", "planned_mm"):
            if readings.get(key) is not None:
                readings[key] = round(readings[key], 6) or 0
        if "coordinates_mm" in dim:
            readings["coordinates_mm"] = [round(value, 6) or 0 for value in dim["coordinates_mm"]]
        if dim.get("projection") and dim.get("witness_points_mm"):
            readings.update(projection=dim["projection"], axis=dim["axis"], witness_points_mm=dim["witness_points_mm"])
        if limits := dim.get("diameter_tolerance"):
            readings["diameter_tolerance"] = {side: round(value, 10) or 0 for side, value in limits.items()}
        elif limits := dim.get("deviations_mm"):
            readings["deviations_mm"] = [round(value, 10) or 0 for value in limits]
        result.append((location, readings))
    return result


def _note_source(native: dict, use_details: bool) -> list[dict] | None:
    if use_details:
        return native["note_details"]
    notes = native.get("native_notes", native.get("note_details"))
    if notes is not None:
        return notes
    text = native.get("note_texts")
    return [{"text": line} for line in text] if text is not None else None


def _notes(notes: list[dict] | None, compare_links: bool) -> list[tuple] | None:
    if notes is None:
        return None
    result = []
    for note in notes:
        location = note.get("sheet"), note.get("view"), note.get("id")
        reading = {key: note[key] for key in ("text", "shaft_control") if key in note}
        if compare_links:
            links = _SW_PROPERTY_LINK.findall(note["symbolic_text"])
            if links:
                reading["property_links"] = [{"scope": scope, "name": name} for scope, name in links]
        result.append((location, reading))
    return result


def _compare_inventory(kind: str, before: list[tuple], after: list[tuple]) -> list[dict]:
    def groups(rows):
        grouped = defaultdict(Counter)
        for location, reading in rows:
            grouped[location][json.dumps(reading, ensure_ascii=False, sort_keys=True)] += 1
        return grouped

    prior, current = groups(before), groups(after)
    changes = []
    for key in dict.fromkeys([*prior, *current]):
        first, second = prior[key], current[key]
        removed, added = first - second, second - first
        sheet, view, identity = key
        location = {"kind": kind, "sheet": sheet, "view": view, "id": identity}
        if identity not in (None, "") and sum(first.values()) == sum(second.values()) == 1 and removed and added:
            before_reading, after_reading = (json.loads(next(iter(counts))) for counts in (removed, added))
            row = {**location, "before": before_reading, "after": after_reading}
            first_links, second_links = (reading.get("property_links", []) for reading in (before_reading, after_reading))
            if first_links != second_links:
                row["property_change"] = "binding_changed"
            elif len(first_links) == 1 and first_links[0]["scope"] == "PRP" and first_links[0]["name"].casefold() in _SW_LAST_SAVED:
                row["property_change"] = "last_saved_date_link"
            changes.append(row)
            continue
        for reading, count in removed.items():
            changes.append({**location, "before": json.loads(reading), "after": None, "count": count})
        for reading, count in added.items():
            changes.append({**location, "before": None, "after": json.loads(reading), "count": count})
    return changes


def stage_review_baseline(out: Path, evidence_path: str, stage: Path, *, project: str, change_id: str, target: str
                          ) -> tuple[dict, str]:
    root = out.resolve()
    path = root / evidence_path
    if path.parent.parent != root or not path.parent.name.startswith("review-") or path.name != "review.json":
        raise ValueError("select the review.json of a previous review in the current change session")
    if path.is_symlink() or path.parent.resolve(strict=True) != path.parent:
        raise ValueError("the review baseline must be inside its own review package")
    payload = path.read_bytes()
    original = json.loads(payload.decode("utf-8-sig"))
    if (original["project"], original["change_id"], original["target"]) != (project, change_id, target):
        raise ValueError("the review baseline belongs to another project, change session, or CAD target")
    saved = stage / "baseline"
    saved.mkdir()
    for row in original["drawings"]:
        if row["pdf"]["status"] != "verified":
            continue
        name, digest = row["pdf"]["file"], row["pdf"]["sha256"]
        if Path(name).name != name or Path(name).suffix.casefold() != ".pdf":
            raise ValueError("invalid PDF filename in the review baseline")
        pdf = path.parent / name
        if pdf.is_symlink() or not pdf.is_file():
            raise ValueError(f"baseline PDF escapes its review package: {name}")
        copy = saved / name
        shutil.copyfile(pdf, copy)
        if _sha256(copy) != digest:
            raise ValueError(f"baseline PDF changed after verification: {name}")
    (saved / "review.json").write_bytes(payload)
    return original, sha256(payload).hexdigest()
