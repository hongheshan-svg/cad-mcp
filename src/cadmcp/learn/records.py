"""学习记录：每个文件一条，CAD 无关。原生回读（inspect/read_native）和离线解析都归一到这里。"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from posixpath import dirname, join, normpath
from typing import Any

SHEETS = {"A0": (1189, 841), "A1": (841, 594), "A2": (594, 420), "A3": (420, 297), "A4": (297, 210)}
NATIVE_EXT = {".sldprt": ("solidworks", "part"), ".sldasm": ("solidworks", "assembly"), ".slddrw": ("solidworks", "drawing"),
              ".prt": ("creo", "part"), ".asm": ("creo", "assembly"), ".drw": ("creo", "drawing")}
OFFLINE_EXT = {".pdf": ("pdf", "drawing"), ".dxf": ("dxf", "drawing"), ".step": ("step", "model"), ".stp": ("step", "model"),
               ".igs": ("igs", "model"), ".iges": ("igs", "model")}
# 编号/名称/材料等常见自定义属性名（中英文、SW/Creo 常见写法）
CODE_KEYS = ("图号", "代号", "零件号", "零件代号", "物料编码", "物料号", "编号", "PartNo", "Part Number", "PartNumber",
             "Number", "DRAWING_NO", "DWG_NO", "CODE")
TITLE_KEYS = ("名称", "零件名称", "Description", "DESCRIPTION", "Title", "TITLE", "NAME")
MATERIAL_KEYS = ("材料", "材质", "Material", "MATERIAL", "PTC_MATERIAL_NAME")
_PRINTED_MASS = re.compile(r"(?:(kg|g)\s*)?(\d+(?:\.\d+)?)(?:\s*(kg|g))?")


def compare_mass_field(printed: str, mass_kg: float | None, *, native_resolution_kg: float) -> dict[str, str | float]:
    """Compare one explicitly unit-bearing weight with a rounded CAD readback."""
    printed = unicodedata.normalize("NFKC", printed).strip().casefold()
    if not printed:
        return {"status": "missing_printed_mass"}
    match = _PRINTED_MASS.fullmatch(printed)
    if not match or bool(match[1]) == bool(match[3]):
        return {"status": "ambiguous_printed_mass"}
    if mass_kg is None:
        return {"status": "missing_model_mass"}

    printed_value = Decimal(match[2])
    to_grams = Decimal(1000 if (match[1] or match[3]) == "kg" else 1)
    resolution_g = Decimal(1).scaleb(printed_value.as_tuple().exponent) * to_grams
    printed_g = printed_value * to_grams
    model_g = Decimal(str(mass_kg)) * 1000
    delta_g = printed_g - model_g
    half_steps = (resolution_g + Decimal(str(native_resolution_kg)) * 1000) / 2
    if abs(delta_g) > half_steps:
        status = "different_beyond_rounding"
    elif printed_g == 0 and model_g > 0:
        status = "printed_zero_for_nonzero_model"
    else:
        status = "consistent_with_rounding"
    return {"status": status, "printed_g": float(printed_g), "model_g": float(model_g),
            "delta_g": float(delta_g), "printed_resolution_g": float(resolution_g)}


def drawing_path_key(path: str) -> str:
    normalized = normpath(path.replace("\\", "/"))
    if normalized.startswith("//") or re.match(r"^[A-Za-z]:/", normalized):
        return normalized.casefold()
    return normalized


def solidworks_session_cache(path: str) -> str | None:
    """Identify the session cache directories observed in SolidWorks readback paths."""
    source = PureWindowsPath(path)
    if not source.is_absolute() or source.drive.startswith("\\\\"):
        return None
    parts = [part.casefold() for part in source.parts[:-1]]
    return next((cache.upper() for temp, session, cache in zip(parts, parts[1:], parts[2:])
                 if temp == "temp" and re.fullmatch(r"swx[0-9]+", session) and cache in {"vc~~", "ic~~"}), None)


def drawing_models(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Link drawings to recorded native references or one unambiguous co-located model."""
    by_path = defaultdict(list)
    by_location = defaultdict(list)
    for row in records:
        if row["kind"] in ("part", "assembly") and row.get("abs"):
            key = drawing_path_key(row["abs"])
            by_path[key].append(row)
            by_location[dirname(key), row["name"].casefold()].append(row)

    links = {}
    for row in records:
        if row["kind"] != "drawing" or not row.get("abs"):
            continue
        directory = dirname(drawing_path_key(row["abs"]))
        if references := row.get("references"):
            matches = {}
            for ref in references:
                key = drawing_path_key(str(ref))
                if not key.startswith("/") and not re.match(r"^[a-z]:/", key):
                    key = drawing_path_key(join(directory, key))
                candidates = by_path.get(key, ())
                if len(candidates) == 1:
                    matches[key] = candidates[0]
            links[row["abs"]] = list(matches.values())
        elif (not row.get("drawing", {}).get("unresolved_references")
              and len(candidates := by_location.get((directory, row["name"].casefold()), ())) == 1):
            links[row["abs"]] = list(candidates)
    return links


def classify(path: Path) -> tuple[str, str] | None:
    """(来源, 种类)；Creo 迭代后缀 .prt.12 也认。"""
    name = path.name.lower()
    name = re.sub(r"\.\d+$", "", name)
    ext = Path(name).suffix
    return NATIVE_EXT.get(ext) or OFFLINE_EXT.get(ext)


def sheet_name(width_mm: float, height_mm: float, tol: float = 0.03) -> str:
    w, h = max(width_mm, height_mm), min(width_mm, height_mm)
    for name, (sw, sh) in SHEETS.items():
        if abs(w - sw) <= sw * tol and abs(h - sh) <= sh * tol:
            return name + ("" if width_mm >= height_mm else "竖")
    return f"{round(w)}x{round(h)}"


def new_record(path: Path, root: Path, source: str, kind: str) -> dict[str, Any]:
    st = path.stat()
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()
    return {"file": rel, "abs": str(path.resolve()), "source": source, "kind": kind,
            "name": re.sub(r"\.\d+$", "", path.name).rsplit(".", 1)[0], "size": st.st_size, "mtime": int(st.st_mtime),
            "properties": {}, "texts": [], "errors": []}


def _prop_list(props: Any) -> dict[str, str]:
    if isinstance(props, dict):
        return {str(k): str(v) for k, v in props.items() if v not in (None, "")}
    out = {}
    for row in props or ():
        if isinstance(row, dict) and row.get("name"):
            value = row.get("resolved", row.get("value"))
            if value not in (None, ""):
                out[str(row["name"])] = str(value)
    return out


def assembly_reference_summary(components: list[dict], unresolved: list[str] | None) -> dict:
    """Classify only exact, unique top-level matches. Preserve all raw unresolved references."""
    counts = Counter(row.get("name") for row in components)
    states = {row["name"]: row.get("suppressed") for row in components
              if row.get("name") and counts[row["name"]] == 1}
    active, suppressed, unknown = [], [], []
    for name in unresolved or ():
        state = states.get(name)
        if state is True:
            suppressed.append(name)
        elif state is False:
            active.append(name)
        else:
            unknown.append(name)
    return dict(reference_status="unchecked" if unresolved is None else "unresolved" if unresolved else "none_reported",
                active_unresolved=active, suppressed_unresolved=suppressed, unclassified_unresolved=unknown,
                active_count=sum(row.get("suppressed") is False for row in components),
                suppressed_count=sum(row.get("suppressed") is True for row in components),
                unknown_count=sum(type(row.get("suppressed")) is not bool for row in components))


def from_native(rec: dict[str, Any], inspect: dict | None, native: dict | None, extras: dict | None) -> dict[str, Any]:
    """把适配器 inspect / read_native 的结果和学习专用回读（extras）归一成记录。"""
    from ..materials import density_review

    inspect, native, extras = inspect or {}, native or {}, extras or {}
    if rec["kind"] == "part" and (body := extras.get("annular_measurements")):
        from .annular import recognize_annular_solid

        shape = recognize_annular_solid(body, allow_equal_chamfers=True)
        if shape["ok"]:
            rec["annular_candidate"] = dict(shape, configuration=inspect.get("configuration"),
                                             measurements=body, production_release=False)
    if review := density_review(inspect):
        rec["density_review"] = review
        rec["volume_mm3"] = inspect["volume_mm3"]
    rec["properties"].update(_prop_list(inspect.get("properties")))
    rec["properties"].update(_prop_list(extras.get("properties")))
    for key in ("material", "mass_kg", "bbox_mm", "density_kg_m3"):
        value = inspect.get(key) if inspect.get(key) is not None else native.get(key)
        if value is not None:
            rec[key] = value
    if feats := inspect.get("features"):
        rec["feature_types"] = dict(Counter(str(f.get("type")) for f in feats if not f.get("suppressed")))
        rec["feature_names"] = [str(f.get("name")) for f in feats][:400]
    if dims := inspect.get("dimensions"):
        rec["model_dims"] = [{"feature": d.get("feature"), "value": d.get("value"), "unit": d.get("unit")}
                             for d in dims if isinstance(d.get("value"), (int, float))][:600]
    comps = inspect.get("components") or extras.get("components") or []
    if comps:
        rec["components"] = [{"name": str(c.get("name") or c.get("instance") or ""),
                              "file": str(c.get("file") or c.get("path") or c.get("source") or ""),
                              **({"configuration": c["configuration"]} if c.get("configuration") else {}),
                              **({"suppression_state": c["suppression_state"]} if type(c.get("suppression_state")) is int else {}),
                              **({"suppressed": c["suppressed"]} if isinstance(c.get("suppressed"), bool) else {})}
                             for c in comps]
    refs = native.get("references") or inspect.get("files") or []
    if refs:
        rec["references"] = [str(r) for r in refs]
    if rec["kind"] == "assembly":
        if center := inspect.get("assembly_center"):
            unresolved = native.get("unresolved_references")
            summary = assembly_reference_summary(rec.get("components", []),
                                                 unresolved if isinstance(unresolved, list) else None)
            rec["assembly_center"] = dict(center, **summary)
        if native.get("verified_empty_assembly"):
            rec["verified_empty_assembly"] = True
        if configuration := inspect.get("configuration"):
            rec["configuration"] = configuration
        if "unresolved_references" in native:
            rec["unresolved_references"] = native["unresolved_references"]
        if scope := native.get("reference_scope"):
            rec["reference_scope"] = scope
    if rec["kind"] == "drawing":
        drawing = rec.setdefault("drawing", {})
        drawing["sheets"] = extras.get("sheets", [])
        drawing["views"] = extras.get("views", [])
        drawing["dims"] = extras.get("dims") or [
            {"kind": d.get("kind"), "value": d.get("value_mm"), "text": (d.get("prefix") or "") + (d.get("suffix") or "")}
            for d in native.get("dimensions", [])]
        notes = list(native.get("note_texts") or [])
        drawing["notes"] = notes
        if details := native.get("note_details"):
            pages = {sheet["name"].casefold(): number for number, sheet in enumerate(drawing["sheets"], 1) if sheet.get("name")}
            drawing["note_details"] = []
            for note in details:
                if not isinstance(note, dict) or not isinstance(note.get("text"), str):
                    continue
                info = {field: note[field] for field in ("text", "id", "view", "sheet_name") if field in note}
                if (name := note.get("sheet_name")) and (page := pages.get(name.casefold())):
                    info["sheet"] = page
                drawing["note_details"].append(info)
        if callouts := native.get("hole_callouts"):
            drawing["hole_callouts"] = callouts
        if "dangling_annotations" in native:
            drawing["dangling_annotations"] = native["dangling_annotations"]
        if "unresolved_references" in native:
            drawing["unresolved_references"] = native["unresolved_references"]
        if "printable_tolerance_notes" in extras:
            drawing["printable_tolerance_notes"] = extras["printable_tolerance_notes"]
        drawing["surface_finishes"] = [str(r.get("text") or r.get("value") or "") for r in native.get("surface_finishes", [])]
        drawing["gtols"] = [str(r.get("text") or "") for r in native.get("tolerance_frames", [])]
        rec["texts"].extend(notes + drawing["surface_finishes"] + [d.get("text", "") for d in drawing["dims"] if d.get("text")])
    rec["texts"].extend(f"{k}: {v}" for k, v in rec["properties"].items())
    return rec


def drawing_tolerance_text(record: dict[str, Any]) -> str:
    texts = record.get("drawing", {}).get("printable_tolerance_notes", record.get("texts", []))
    return "\n".join(map(str, texts))


def pick(props: dict[str, str], keys: tuple[str, ...]) -> str | None:
    lower = {k.casefold(): v for k, v in props.items()}
    for key in keys:
        if (v := lower.get(key.casefold())) and not v.startswith("$PRP") and not v.startswith("&"):
            return v
    return None
