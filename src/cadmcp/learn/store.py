"""学习结果目录：corpus/（扫描记录）、draft.yaml + report.md（待确认）、conventions.yaml（已确认，生效）、
index.json（相似件索引，直接可用）。"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml

from .. import general_tolerances
from . import textmine as tm
from .aggregate import build_draft, report
from .drawing_sources import drawing_pdf_references, matching_drawing_links, recorded_drawing_number
from .production_titles import legacy_property_names
from .records import (CODE_KEYS, MATERIAL_KEYS, TITLE_KEYS, drawing_models, drawing_path_key, drawing_tolerance_text, pick,
                      solidworks_session_cache)
from .scan import load
from .motor_evidence import motor_review
from .sw_saved_index import saved_component_names

# 常见原生属性名 → 平台标题栏字段
TITLE_FIELDS = {k.casefold(): v for k, v in {
    "DrawnBy": "designer", "设计": "designer", "设计者": "designer", "制图": "designer", "绘图": "designer",
    "CheckedBy": "checker", "审核": "checker", "校对": "checker", "ApprovedBy": "approver", "批准": "approver",
    "Revision": "revision", "版本": "revision"}.items()}
GENERAL_TOL_OK = re.compile(r"^(GB/T 1804|ISO 2768)-[fmcv]$")
GENERAL_GEO_OK = re.compile(r"^(GB/T 1184|ISO 2768)-[HKL]$")


def _tokens(text: str) -> set[str]:
    text = str(text).casefold()
    return {t for t in re.findall(r"[a-z0-9]+|[一-鿿]", text) if t}


def _note_key(text: str) -> str:
    compact = "".join(unicodedata.normalize("NFKC", text).casefold().split())
    return re.sub(r"(?<=\d)μm", "um", compact)


def _drawing_note_reference(record: dict[str, Any]) -> dict[str, Any] | None:
    if (record["source"] not in {"solidworks", "creo"} or record.get("read_level") == "saved_index"
            or record.get("errors")):
        return None
    drawing = record.get("drawing", {})
    details = drawing.get("note_details") or ()
    notes, located = [], set()
    for note in details:
        text = note.get("text")
        if isinstance(text, str) and tm.manufacturing_note(text):
            fields = {name: note[name] for name in ("id", "view", "sheet", "sheet_name", "leader_tip_on_sheet_mm", "evidence_file")
                      if note.get(name) is not None}
            candidate = {"text": text, **fields}
            if candidate not in notes:
                notes.append(candidate)
            located.add(text)
    for text in dict.fromkeys(drawing.get("notes") or ()):
        if isinstance(text, str) and text not in located and tm.manufacturing_note(text):
            notes.append({"text": text})
    if not notes:
        return None
    return {"file": record["abs"], "model_references": record.get("references") or [], "notes": notes,
            **{field: record[field] for field in ("size", "mtime") if field in record}}


def _native_drawing_evidence(record: dict[str, Any]) -> dict[str, Any] | None:
    if record["kind"] != "drawing" or record["source"] not in {"solidworks", "creo"} or record.get("read_level") == "saved_index":
        return None
    drawing = record.get("drawing", {})
    evidence = {key: drawing[key] for key in ("sheets", "views", "hole_callouts") if drawing.get(key)}
    if references := record.get("references"):
        cache_paths = [path for path in references if record["source"] == "solidworks" and solidworks_session_cache(path)]
        evidence["model_references"] = [path for path in references if path not in cache_paths]
        if cache_paths:
            evidence["session_cache_references"] = cache_paths
    if "dims" in drawing:
        evidence["dimension_count"] = len(drawing["dims"])
    if errors := record.get("errors"):
        evidence["readback_errors"] = errors
    return evidence or None


def _drawing_layout_references(model: dict[str, Any], drawings_by_path: dict[str, dict]) -> list[dict]:
    """Use saved drawing layouts only when a native view actually references the model."""
    model_key = drawing_path_key(model["file"])
    layouts = []
    for key in dict.fromkeys(map(drawing_path_key, model.get("drawings", ()))):
        if not (drawing := drawings_by_path.get(key)):
            continue
        native = drawing["native_drawing"]
        references = native.get("model_references", ())
        if model_key not in {drawing_path_key(file) for file in references}:
            continue
        if not (native.get("sheets") or native.get("views")):
            continue
        layout = {"file": drawing["file"], "model_references": references,
                  **{field: native[field] for field in ("sheets", "views", "readback_errors", "session_cache_references")
                     if field in native}}
        for issue in drawing.get("drawing_issue_references", ()):
            if drawing_path_key(issue["file"]) == key:
                for field in ("unresolved_references", "dangling_annotations"):
                    if issue.get(field):
                        layout[field] = issue[field]
        layouts.append(layout)
    return layouts


def _assembly_reference_evidence(record: dict[str, Any]) -> dict[str, Any] | None:
    if record["kind"] != "assembly" or record["source"] != "solidworks" or record.get("read_level") == "saved_index":
        return None
    refs = record.get("references") or ()
    unresolved = set(record.get("unresolved_references") or ())
    scope = record.get("reference_scope")
    paths, cache_paths, unresolved_instances, suppressed_instances = [], [], [], []
    components: dict[str, list[str]] = {}
    for component in record.get("components", ()):
        file, instance = component["file"], component["name"]
        components.setdefault(drawing_path_key(file), []).append(instance)
        suppressed = component.get("suppressed") is True
        if instance not in unresolved and not suppressed:
            continue
        detail = {"instance": instance, **({"reported_file": file} if file else {}),
                  **{key: component[key] for key in ("configuration", "suppressed", "suppression_state") if key in component}}
        if instance in unresolved:
            unresolved_instances.append(detail)
        if suppressed:
            suppressed_instances.append(detail)
    if not (refs or unresolved or suppressed_instances or scope):
        return None
    for path in dict.fromkeys(refs):
        if cache := solidworks_session_cache(path):
            cache_paths.append({"file": path, "cache_directory": cache,
                                "instances": components.get(drawing_path_key(path), [])})
        elif PureWindowsPath(path).is_absolute():
            paths.append(path)
    return {"model_references": paths, "session_cache_references": cache_paths,
            **({"reference_scope": scope} if scope else {}),
            **({"unresolved_instances": unresolved_instances} if unresolved_instances else {}),
            **({"suppressed_instances": suppressed_instances} if suppressed_instances else {}),
            **({"readback_errors": errors} if (errors := record.get("errors")) else {}),
            **{key: record[key] for key in ("configuration", "unresolved_references") if key in record}}


def _archive_reference_users(index: list[dict]) -> dict[str, dict[str, dict]]:
    """Index positive native references by exact model path, including references across archives."""
    users: dict[str, dict[str, dict]] = defaultdict(dict)
    for row in index:
        evidence = row.get("assembly_references") or row.get("native_drawing") or {}
        if not (references := evidence.get("model_references")):
            continue
        owner = drawing_path_key(row["file"])
        for model in references:
            if (not (PureWindowsPath(model).is_absolute() or PurePosixPath(model).is_absolute())
                    or row.get("source") == "solidworks" and solidworks_session_cache(model)):
                continue
            key = drawing_path_key(model)
            uses = {"file": row["file"], "kind": row["kind"], "referenced_file": model}
            if "configuration" in evidence:
                uses["configuration"] = evidence["configuration"]
            users[key].setdefault(owner, uses)
    return users


def _archive_uses(file: str, users: dict[str, dict[str, dict]]) -> list[dict]:
    root = drawing_path_key(file)
    seen = {root}
    pending = deque([(root, 1)])
    results = []
    while pending:
        model, depth = pending.popleft()
        for key, use in sorted(users.get(model, {}).items()):
            if key not in seen:
                seen.add(key)
                results.append({**use, "depth": depth})
                pending.append((key, depth + 1))
    return results


def _drawing_reference_models(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Index SolidWorks paths resolved by drawing views ahead of model readback."""
    read_models = {drawing_path_key(row["abs"]) for row in records if row["kind"] in {"part", "assembly"}}
    by_path = {}
    for drawing in records:
        if drawing["source"] != "solidworks" or drawing["kind"] != "drawing" or drawing.get("errors"):
            continue
        for reference in drawing.get("references") or ():
            reference = str(reference)
            path = PureWindowsPath(reference)
            kind = {".sldprt": "part", ".sldasm": "assembly"}.get(path.suffix.casefold())
            if not path.is_absolute() or not kind or solidworks_session_cache(reference):
                continue
            key = drawing_path_key(reference)
            if key in read_models:
                continue
            model = by_path.setdefault(key, {"file": reference, "name": path.stem, "kind": kind,
                                            "source": "solidworks", "read_level": "drawing_reference",
                                            "code": "", "title": "", "bbox_mm": None, "material": "",
                                            "mass_kg": None, "feature_types": {}, "drawings": []})
            if drawing["abs"] not in model["drawings"]:
                model["drawings"].append(drawing["abs"])
    return list(by_path.values())


def build_index(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pdf_refs = drawing_pdf_references(records)
    drawings: dict[str, list[str]] = {}
    for drawing, models in drawing_models(records).items():
        for model in models:
            drawings.setdefault(model["abs"], []).append(drawing)
    tolerance_refs, issue_refs, title_block_refs, note_refs = {}, {}, {}, {}
    model_note_refs = {}
    for row in records:
        if row["kind"] == "drawing":
            if reference := _drawing_note_reference(row):
                note_refs[row["abs"]] = [reference]
                for model in dict.fromkeys(map(drawing_path_key, reference["model_references"])):
                    model_note_refs.setdefault(model, []).append(reference)
            text = tm.clean_mtext(drawing_tolerance_text(row))
            notes = list(dict.fromkeys(item["text"] for item in general_tolerances.declarations([text])))
            if notes:
                tolerance_refs[row["abs"]] = {"file": row["abs"], "notes": notes}
            issues = {field: entries for field in ("dangling_annotations", "unresolved_references")
                      if (entries := row.get("drawing", {}).get(field))}
            if issues:
                issue_refs[row["abs"]] = {"file": row["abs"], **issues}
            for comparison in row.get("drawing", {}).get("title_block_comparisons", ()):
                key = row["abs"], comparison["model"]
                title_block_refs.setdefault(key, []).append({"file": row["abs"], **comparison})
    index = []
    for r in records:
        if r["kind"] not in ("part", "assembly", "drawing"):
            continue
        props = r.get("properties", {})
        bbox = sorted((float(v) for v in r.get("bbox_mm") or ()), reverse=True)
        title = pick(props, TITLE_KEYS) or ""
        material = r.get("material") or pick(props, MATERIAL_KEYS) or ""
        linked = drawings.get(r["abs"], [])
        drawing_files = [r["abs"]] if r["kind"] == "drawing" else linked
        issues = [issue_refs[drawing] for drawing in drawing_files if drawing in issue_refs]
        title_blocks = [comparison for drawing in linked
                        for comparison in title_block_refs.get((drawing, r["abs"]), ())]
        saved = r.get("saved_index", {})
        saved_text = {field: value[:320] for field, value in saved.get("text_fields", {}).items()}
        component_names = []
        if r["kind"] == "assembly" and r["source"] == "solidworks":
            component_names = (saved_component_names(r) if r.get("read_level") == "saved_index"
                               else [c["name"] for c in r.get("components", ()) if c.get("name")])
        process_notes = (note_refs.get(r["abs"]) if r["kind"] == "drawing"
                         else model_note_refs.get(drawing_path_key(r["abs"])))
        index.append({"name": r["name"], "kind": r["kind"], "file": r["abs"], "source": r["source"],
                      **({"motor_review": review} if (review := motor_review(r)) else {}),
                      "code": pick(props, CODE_KEYS) or "", "title": title,
                      **({"recorded_drawing_number": number} if r["kind"] == "drawing"
                         and (number := recorded_drawing_number(r)) else {}),
                      "material": tm.normalize_material(material) if material else "",
                      "bbox_mm": [round(v, 2) for v in bbox] if len(bbox) == 3 else None,
                      **({"bbox_approx": True} if r.get("bbox_approx") else {}),
                      **({"step_drawing": summary} if (summary := r.get("step_drawing")) else {}),
                      **({"native_drawing": native} if (native := _native_drawing_evidence(r)) else {}),
                      **({"assembly_references": refs} if (refs := _assembly_reference_evidence(r)) else {}),
                      **({"component_names": list(dict.fromkeys(component_names))} if component_names else {}),
                      **({"component_name_comparison": comparison} if (comparison := r.get("component_name_comparison")) else {}),
                      **({"saved_assembly_snapshot": assembly_snapshot} if r["kind"] == "assembly"
                         and (assembly_snapshot := r.get("saved_assembly_snapshot")) else {}),
                      **({"read_level": "saved_index", "saved_index": {"text_excerpts": saved_text,
                         "properties": props, "size": r["size"], "mtime": r["mtime"],
                         "method": saved.get("method", "windows_ifilter"),
                         "truncated_fields": saved.get("truncated_fields", [])}} if r.get("read_level") == "saved_index" else {}),
                      **({"dwg_drawing": {**dwg, "dimension_examples": r.get("drawing", {}).get("dims", [])[:24],
                                          "readback_errors": r.get("errors", [])}} if (dwg := r.get("dwg_drawing")) else {}),
                      **({"readback_snapshot": snapshot} if (snapshot := r.get("readback_snapshot")) else {}),
                      **({"ocr_candidate_pages": pages} if r["source"] == "pdf" and (pages := r.get("ocr_candidate_pages")) else {}),
                      "mass_kg": r.get("mass_kg"), "feature_types": r.get("feature_types", {}),
                      **({"density_kg_m3": r["density_kg_m3"]} if r.get("density_kg_m3") is not None else {}),
                      **({"material_readback": readback} if (readback := r.get("material_readback")) else {}),
                      "drawings": linked,
                      "drawing_tolerance_references": [tolerance_refs[drawing] for drawing in drawing_files if drawing in tolerance_refs],
                      **({"drawing_note_references": process_notes} if process_notes else {}),
                      **({"drawing_issue_references": issues} if issues else {}),
                      **({"drawing_title_block_references": title_blocks} if title_blocks else {}),
                      **({"drawing_pdf_references": refs} if (refs := pdf_refs.get(drawing_path_key(r["abs"]))) else {}),
                      **({"production_references": production} if (production := r.get("production_references")) else {}),
                      **({"creo_export_sources": sources} if (sources := r.get("creo_export_sources")) else {}),
                      **({"step_export_candidates": exports} if (exports := r.get("step_export_candidates")) else {}),
                      **({"solidworks_export_sources": sources} if (sources := r.get("solidworks_export_sources")) else {})})
    for model in _drawing_reference_models(records):
        model["drawing_tolerance_references"] = [tolerance_refs[file] for file in model["drawings"] if file in tolerance_refs]
        if issues := [issue_refs[file] for file in model["drawings"] if file in issue_refs]:
            model["drawing_issue_references"] = issues
        if references := model_note_refs.get(drawing_path_key(model["file"])):
            model["drawing_note_references"] = references
        if refs := pdf_refs.get(drawing_path_key(model["file"])):
            model["drawing_pdf_references"] = refs
        index.append(model)
    return index


class Learned:
    def __init__(self, root: Path):
        self.root = Path(root)

    @property
    def corpus(self) -> Path:
        return self.root / "corpus"

    def _read(self, name: str, default):
        path = self.root / name
        if not path.is_file():
            return default
        text = path.read_text(encoding="utf-8")
        return (json.loads(text) if name.endswith(".json") else yaml.safe_load(text)) or default

    def _write(self, name: str, data) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / name
        tmp = path.with_suffix(path.suffix + ".tmp")
        if name.endswith(".json"):
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        elif name.endswith(".yaml"):
            tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=200), encoding="utf-8")
        else:
            tmp.write_text(data, encoding="utf-8")
        tmp.replace(path)
        return path

    def manufacturing_review_references(self, drawing_sources: set[Path], model_sources: set[Path]
                                        ) -> tuple[dict[Path, list[dict]], dict[Path, list[dict]]]:
        title_blocks: dict[Path, list[dict]] = {}
        production: dict[Path, list[dict]] = {}
        for row in self._read("index.json", []):
            if detail := row.get("production_references"):
                model = Path(row["file"])
                if model in model_sources:
                    matches = production.setdefault(model, [])
                    if detail not in matches:
                        matches.append(detail)
            for reference in row.get("drawing_title_block_references", ()):
                drawing = Path(reference["file"])
                revision_basis = reference.get("revision_evidence", {}).get("basis")
                if drawing in drawing_sources and (reference.get("review_items") or revision_basis == "purchase_bom"):
                    matches = title_blocks.setdefault(drawing, [])
                    if reference not in matches:
                        matches.append(reference)
        return title_blocks, production

    # ---- 草案与审批 ----
    def make_draft(self, *, records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if records is None:
            records = load(self.corpus)
        draft = build_draft([row for row in records if row.get("read_level") != "saved_index"])
        approved = {i["id"] for i in self.approved_items()}
        for item in draft["items"]:  # 已确认过的条目在新草案里保持勾选
            item["enabled"] = item["id"] in approved
        draft["generated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._write("draft.yaml", draft)
        self._write("report.md", report(draft))
        self._write("index.json", build_index(records))
        return draft

    def approve(self, ids: list[str] | None = None, by: str = "") -> dict[str, Any]:
        """ids=None：采用 draft.yaml 里 enabled: true 的条目；给了 ids：采用这些条目（其他已确认的保留）。"""
        draft = self._read("draft.yaml", {})
        items = {i["id"]: i for i in draft.get("items", [])}
        if not items:
            raise ValueError("没有草案：先运行 cadmcp learn draft")
        current = {i["id"]: i for i in self.approved_items()}
        if ids is None:
            chosen = {k: v for k, v in items.items() if v.get("enabled")}
            current = {k: v for k, v in current.items() if k not in items or k in chosen}
        else:
            missing = [i for i in ids if i not in items]
            if missing:
                raise ValueError(f"草案里没有这些条目：{missing}")
            chosen = {k: items[k] for k in ids}
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for k, v in chosen.items():
            current[k] = {**v, "enabled": True, "approved_at": stamp, "approved_by": by}
        errors = self._check(current.values())
        if errors:
            raise ValueError("；".join(errors))
        self._write("conventions.yaml", {"version": 1, "items": list(current.values())})
        return {"approved": len(current), "added": sorted(chosen)}

    def revoke(self, ids: list[str]) -> dict[str, Any]:
        current = [i for i in self.approved_items() if i["id"] not in set(ids)]
        self._write("conventions.yaml", {"version": 1, "items": current})
        return {"approved": len(current)}

    @staticmethod
    def _check(items) -> list[str]:
        errors = []
        for i in items:
            if i["id"] == "drawing.general_tolerance" and not GENERAL_TOL_OK.match(str(i["value"])):
                errors.append(f"{i['id']} 值 {i['value']!r} 不是有效的未注公差（例：GB/T 1804-m）")
            if i["id"] == "drawing.general_geometric_tolerance" and not GENERAL_GEO_OK.match(str(i["value"])):
                errors.append(f"{i['id']} 值 {i['value']!r} 不是有效的未注几何公差（例：GB/T 1184-K）")
        return errors

    def approved_items(self) -> list[dict[str, Any]]:
        return [i for i in self._read("conventions.yaml", {}).get("items", []) if i.get("enabled", True)]

    # ---- 生效 ----
    def conventions(self, category: str | None = None) -> dict[str, Any]:
        groups: dict[str, list] = {}
        for i in self.approved_items():
            if category and i["category"] != category:
                continue
            groups.setdefault(i["category"], []).append({k: i[k] for k in ("id", "key", "value", "support", "of", "note")})
        return groups

    def drawing_defaults(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i in self.approved_items():
            if i["id"] in ("drawing.general_tolerance", "drawing.general_geometric_tolerance"):
                out[i["key"]] = i["value"]
            elif i["category"] == "title_block":
                key = TITLE_FIELDS.get(i["key"].casefold(), i["key"])
                out.setdefault("title_block", {})[key] = str(i["value"])
        return out

    def library_items(self, query: str = "", category: str | None = None, *, include_archive: bool = False) -> list[dict[str, Any]]:
        q = query.strip().casefold()
        out = []
        groups = [("learned", self.approved_items())]
        if include_archive:
            groups.append(("archive", self._read("draft.yaml", {}).get("items", [])))
        for origin, entries in groups:
            for entry in entries:
                if entry["category"] != "library":
                    continue
                value = entry["value"]
                candidates = value.get("source_candidates", ())
                if (category and value.get("category") != category) or (origin == "archive" and not candidates):
                    continue
                titles = " ".join(f"{row['title']} {row.get('brand', '')}" for row in candidates)
                text = f"{value.get('code', '')} {value.get('title', '')} {value.get('brand', '')} {titles}".casefold()
                if q not in text:
                    continue
                hint = ("核对来源及当前组件接口后，用 cad_change_begin(sources=[file]) 导入工作区，再用 file: 引用组件"
                        if value.get("file") else "按来源路径、图号及构型选取 source_candidates 中的模型，核对接口后导入工作区")
                out.append({**value, "origin": origin, "used_in": entry["support"], "hint": hint})
        return out

    def find_similar(self, kind: str | None = None, bbox_mm: list[float] | None = None, material: str | None = None,
                     text: str = "", limit: int = 10, *, drawing_code: str | None = None,
                     revision: str | None = None, source_dir: str | None = None) -> list[dict[str, Any]]:
        index = self._read("index.json", [])
        want = sorted((float(v) for v in bbox_mm), reverse=True) if bbox_mm else None
        words = _tokens(text)
        query = text.strip()
        folded_query = query.casefold()
        note_query = _note_key(query)
        search_notes = bool(re.search(r"[一-鿿]{2}", note_query) or
                            (len(note_query) >= 4 and any(char.isalpha() for char in note_query)))
        ocr_code = re.compile(r"(?<![a-z0-9._/-])" + re.escape(query) + r"(?![a-z0-9._/-])", re.IGNORECASE) if (
            kind == "drawing" and re.fullmatch(r"[a-zA-Z0-9]+(?:[._/-][a-zA-Z0-9]+)*", query)
            and any(char.isdigit() for char in query)) else None
        mat = tm.normalize_material(material) if material else None
        code = (drawing_code or "").strip().casefold()
        version = (revision or "").strip().casefold()
        directory = drawing_path_key(source_dir.strip()).rstrip("/") + "/" if source_dir else ""
        exact_reasons = [label for value, label in ((code, "完整图号匹配"), (version, "已核对版次匹配"),
                                                     (directory, "源目录匹配")) if value]
        scored = []
        kinds = {kind} if kind else {"part", "assembly"}
        for row in index:
            if row["kind"] not in kinds:
                continue
            if directory and not drawing_path_key(row["file"]).startswith(directory):
                continue
            if code or version:
                links = matching_drawing_links(row, code, version)
                recorded_codes = {str(row.get(key) or "").strip().casefold() for key in ("code", "recorded_drawing_number")}
                if not links and (version or code not in recorded_codes):
                    continue
                row = {**row, "drawing_pdf_references": links}
                if version:
                    drawings = {drawing_path_key(link["drawing"]) for link in links}
                    row["drawings"] = [path for path in row.get("drawings", ()) if drawing_path_key(path) in drawings]
            score, why = float(len(exact_reasons)), list(exact_reasons)
            ocr_matches = []
            if want and row.get("bbox_mm"):
                dist = math.sqrt(sum(math.log(max(a, 0.1) / max(b, 0.1)) ** 2 for a, b in zip(want, row["bbox_mm"])))
                score += max(0.0, 1 - dist / 1.5) * 3
                why.append(f"尺寸 {row['bbox_mm']}")
            if mat and row.get("material"):
                if row["material"] == mat:
                    score += 1
                    why.append("材料相同")
            if words:
                hay = _tokens(f"{row['name']} {row['title']} {row['code']} {' '.join(row.get('feature_types', {}))}")
                overlap = len(words & hay) / len(words)
                text_score = overlap * 2
                if overlap:
                    why.append(f"名称匹配 {overlap:.0%}")
                    if row.get("read_level") == "drawing_reference":
                        why.append("SolidWorks 图纸已解析的模型引用")
                if ocr_code:
                    for page in row.get("ocr_candidate_pages", ()):
                        if matches := [line for line in page["lines"] if ocr_code.search(line)]:
                            ocr_matches.append({"page": page["page"], "lines": matches, "method": "ocr"})
                    if ocr_matches:
                        text_score = max(text_score, 1.5)
                        why.append("OCR 图号候选，待核对原页")
                saved_properties = row.get("saved_index", {}).get("properties", {})
                if search_notes and any(unicodedata.normalize("NFKC", folded_query) in e["excerpt"].casefold()
                                        for e in row.get("motor_review", {}).get("evidence", ())):
                    text_score = max(text_score, 1.0)
                    why.append("电机类型复核线索匹配")
                matching = [key for key in ("ARTICLE", "MODEL", "STANDARD", *legacy_property_names())
                            if saved_properties and len(query) >= 3 and saved_properties.get(key, "").casefold() == folded_query]
                if matching:
                    text_score = max(text_score, 2.0)
                    why.append(f"已保存属性 {' / '.join(matching)} 匹配")
                if kind == "assembly" and search_notes and row.get("component_names"):
                    hits = [name for name in row["component_names"] if folded_query in name.casefold()]
                    if hits:
                        saved = row.get("read_level") == "saved_index"
                        row = {**row, "component_matches": {"basis": "saved_index" if saved else "native",
                                                            "names": hits[:10], "total": len(hits)}}
                        # A full instance base name outranks partial token hits on generic suffixes (e.g. ASM).
                        exact = any(folded_query in (name.casefold(), re.sub(r"-\d+$", "", name.casefold()))
                                    for name in hits)
                        text_score = max(text_score, (1.75 if exact else 1.0) + (0 if saved else .2))
                        why.append("保存索引实例名候选" if saved else "原生装配实例名匹配")
                if search_notes and any(note_query in _note_key(note["text"])
                                        for drawing in row.get("drawing_note_references", ()) for note in drawing["notes"]):
                    text_score = max(text_score, 1.25)
                    why.append("原生图工艺说明匹配")
                score += text_score
            if score > 0:
                if row.get("read_level") == "saved_index":
                    why.append("SolidWorks 已保存索引，特征和尺寸为原文件文字候选")
                scored.append((score, row, why, ocr_matches))
        # 同等匹配优先返回原生模型、关联工程图和直接观察到的装配用途。
        scored.sort(key=lambda item: (-item[0], {"saved_index": 1, "drawing_reference": 2}.get(item[1].get("read_level"), 0),
                                      item[1].get("source") not in {"solidworks", "creo"},
                                      not item[1].get("drawings"), not item[1].get("production_references"),
                                      not item[1].get("production_references", {}).get("assembly_usage"),
                                      not item[1].get("drawing_pdf_references"),
                                      not item[1].get("creo_export_sources"),
                                      all(source.get("basis") == "unique_sibling_directories_and_basename"
                                          for source in item[1].get("creo_export_sources", ()))))
        selected = scored[:limit]
        users = _archive_reference_users(index) if code and any(row["kind"] in {"part", "assembly"} for _, row, _, _ in selected) else {}
        drawing_keys = {drawing_path_key(file) for _, row, _, _ in selected if row["kind"] in {"part", "assembly"}
                        for file in row.get("drawings", ())}
        drawings_by_path = {}
        if drawing_keys:
            drawings_by_path = {key: row for row in index if row["kind"] == "drawing" and row.get("native_drawing")
                                and (key := drawing_path_key(row["file"])) in drawing_keys}
        results = []
        for score, row, why, matches in selected:
            found = {**{key: value for key, value in row.items() if key not in {"ocr_candidate_pages", "component_names"}},
                     "score": round(score, 3), "why": "；".join(why),
                     **({"ocr_matches": matches} if matches else {})}
            if (comparison := row.get("component_name_comparison")) and comparison["status"] == "review":
                found["why"] += "；保存索引与原生实例名有差异，复核构型和引用"
            if row.get("motor_review"):
                found["why"] += "；电机类型标注有差异，需核对订货号与铭牌"
            if code and row["kind"] in {"part", "assembly"}:
                found["archive_uses"] = _archive_uses(row["file"], users)
            # An active-only survey omits truly suppressed instances. Some old
            # surveys also used IsSuppressed, which conflates lightweight and
            # suppressed. Preserve the observations but flag contradictory rows
            # even when querying an index built before this check existed.
            refs = row.get("assembly_references") or {}
            if refs.get("reference_scope") == "active_occurrences":
                unresolved = set(refs.get("unresolved_references", ()))
                conflicts = [item for item in refs.get("suppressed_instances", ()) if item["instance"] in unresolved]
                if conflicts:
                    found["assembly_state_conflicts"] = conflicts
            if row["kind"] in {"part", "assembly"} and (layouts := _drawing_layout_references(row, drawings_by_path)):
                found["drawing_layout_references"] = layouts
            results.append(found)
        return results

    def status(self) -> dict[str, Any]:
        draft = self._read("draft.yaml", {})
        index = self._read("index.json", [])
        drawings = sum(row["kind"] == "drawing" for row in index)
        references = sum(row.get("read_level") == "drawing_reference" for row in index)
        saved_models = sum(row.get("read_level") == "saved_index" and row["kind"] != "drawing" for row in index)
        return {"dir": str(self.root), "records": len(load(self.corpus)),
                "draft_items": len(draft.get("items", [])), "draft_generated": draft.get("generated"),
                "approved": len(self.approved_items()), "indexed_models": len(index) - drawings - references - saved_models,
                "indexed_drawings": drawings, "indexed_reference_models": references, "indexed_saved_index_models": saved_models}
