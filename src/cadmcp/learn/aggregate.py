"""把语料统计成“本公司习惯”草案：每条带支持度和例子文件，默认 enabled: false，等人工勾选。"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from posixpath import dirname, join
from typing import Any

from .. import general_tolerances
from . import textmine as tm
from .records import (CODE_KEYS, MATERIAL_KEYS, TITLE_KEYS, drawing_models, drawing_path_key, drawing_tolerance_text, pick,
                      solidworks_session_cache)

# 标准件/外购件：名称像标准号、规格或常见外购件
STANDARD_NAME = re.compile(r"GB[/_ -]?T?[_ ]?\d|ISO[_ ]?\d|DIN[_ ]?\d|JIS|^M\d+[xX×]|螺钉|螺栓|螺母|垫圈|销|挡圈|键\b|轴承", re.I)
BEARING_CODE = re.compile(r"(?:\d{4,5}|(?:NU|NJ)\d{3,4})(?:-2RS|-2Z|ZZ|RS)?", re.I)
PURCHASED_NAME = re.compile(r"气缸|电机|马达|减速机|导轨|滑块|丝杠|联轴器|传感器|气爪|直线轴承|同步带|同步轮|拖链|真空吸盘|管接头|"
                            r"MISUMI|米思米|怡合达|SMC|AIRTAC|亚德客|HIWIN|上银|THK|NSK|SKF|FESTO|CKD|oriental|东方", re.I)
SOURCE_KEYS = ("来源", "类型", "零件类型", "采购类型", "Source", "TYPE", "MAKE_BUY", "外购")
BRAND_KEYS = ("品牌", "厂商", "Manufacturer", "Brand")


def _item(items: list, category: str, key: str, value: Any, support: int, total: int, examples: list[str],
          applies: str, note: str = "") -> None:
    ratio = round(support / total, 3) if total else 0
    items.append({"id": f"{category}.{key}", "category": category, "key": key, "value": value,
                  "support": support, "of": total, "ratio": ratio, "examples": examples[:5],
                  "applies": applies, "note": note, "enabled": False})


def _stem(path: str) -> str:
    """Windows 和 POSIX 路径都按文件名取主名（Creo 迭代后缀 .prt.3 一并去掉）。"""
    name = re.split(r"[\\/]", str(path))[-1]
    return re.sub(r"\.\d+$", "", name).rsplit(".", 1)[0]


def _top(counter: Counter, n: int) -> list[tuple[Any, int]]:
    return counter.most_common(n)


def _bbox_class(bbox) -> str | None:
    if not bbox or len(bbox) != 3 or min(bbox) <= 0:
        return None
    m = max(bbox)
    for limit, name in ((50, "≤50"), (120, "50–120"), (250, "120–250"), (500, "250–500"), (1000, "500–1000")):
        if m <= limit:
            return name
    return ">1000"


def _library_items(items: list[dict], models: list[dict], assemblies: list[dict]) -> None:
    by_path = {drawing_path_key(row["abs"]): row for row in models if row.get("abs")}
    by_stem: dict[str, dict[str, str]] = defaultdict(dict)
    for key, row in by_path.items():
        by_stem[_stem(row["abs"]).casefold()][key] = row["abs"]
    labels = {}
    usage: dict[str, set[str]] = defaultdict(set)
    sources: dict[str, dict[str, dict]] = defaultdict(dict)
    for assembly in assemblies:
        owner = assembly.get("abs") or assembly["file"]
        unresolved = set(assembly.get("unresolved_references") or ())
        references = {drawing_path_key(file): file for file in assembly.get("references", ())}
        for component in assembly.get("components", ()):
            file = component.get("file") or ""
            instance = component.get("name", "")
            if component.get("suppressed") or instance in unresolved or solidworks_session_cache(file):
                continue
            stem = _stem(file) if file else re.sub(r"[-<]\d+>?$", "", instance)
            if not stem or "\ufffd" in stem:
                continue
            code = stem.casefold()
            labels.setdefault(code, stem)
            usage[code].add(owner)
            if not file:
                continue
            path = drawing_path_key(file)
            if not (PureWindowsPath(file).is_absolute() or PurePosixPath(file).is_absolute()):
                path = drawing_path_key(join(dirname(owner.replace("\\", "/")), file.replace("\\", "/")))
                matched = references.get(path) or by_path.get(path, {}).get("abs")
                if not matched:
                    continue
                file = matched
            entry = sources[code].setdefault(path, {"file": file, "used_by": set(), "loaded_by": set()})
            entry["used_by"].add(owner)
            if path in references:
                entry["file"] = references[path]
                entry["loaded_by"].add(owner)
    for code, used in sorted(usage.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        stem = labels[code]
        observed = sources[code]
        candidates = observed or {key: {"file": file, "used_by": set(), "loaded_by": set()}
                                  for key, file in by_stem.get(code, {}).items()}
        choices = []
        classification = [stem]
        source_labels = []
        known = False
        for key, candidate in sorted(candidates.items()):
            record = by_path.get(key)
            known |= record is not None
            properties = record.get("properties", {}) if record else {}
            title = pick(properties, TITLE_KEYS) or stem
            if "\ufffd" in title:
                title = stem
            source_label = pick(properties, SOURCE_KEYS) or ""
            brand = pick(properties, BRAND_KEYS) or ""
            classification.extend((title, source_label, brand))
            source_labels.append(source_label)
            used_by, loaded_by = candidate["used_by"], candidate["loaded_by"]
            basis = "loaded_reference" if loaded_by else "reported_path" if used_by else "same_basename"
            choices.append({"file": candidate["file"], "basis": basis, "title": title, **({"brand": brand} if brand else {}),
                            **{key: record[key] for key in ("source", "bbox_mm", "mass_kg", "material") if record and key in record},
                            "used_by": sorted(used_by)[:5], "loaded_by": sorted(loaded_by)[:5]})
        hay = " ".join(classification)
        standard_code = BEARING_CODE.fullmatch(stem.strip()) or STANDARD_NAME.search(stem)
        if standard_code or STANDARD_NAME.search(hay) or any("标准" in label for label in source_labels):
            category = "standard"
        elif PURCHASED_NAME.search(hay) or any("外购" in label or "采购" in label for label in source_labels):
            category = "purchased"
        else:
            continue
        if len(used) < 2 and not (known and observed and (standard_code or PURCHASED_NAME.search(hay))):
            continue
        selected = choices[0] if len(choices) == 1 and observed else {}
        value = {"code": stem, "title": selected.get("title", stem), "category": category,
                 **{key: selected.get(key) for key in ("file", "bbox_mm", "mass_kg", "material")},
                 **({"brand": selected["brand"]} if "brand" in selected else {}),
                 "source_candidates": choices}
        _item(items, "library", stem, value, len(used), len(assemblies), sorted(used), "auto",
              "按出现于装配的实际归档路径提供来源，核对图号、构型及接口后复用。")


def evidence_key(row):
    """Only collapse complete intrinsic observations. Assembly usage stays path-specific."""
    from .scan import offline_key

    if row.get("source") != "solidworks":
        return offline_key(row)
    snapshot = row.get("readback_snapshot") or {}
    digest = snapshot.get("source_sha256")
    if (row.get("kind") != "part" or row.get("status") != "ok" or row.get("errors")
            or row.get("read_level") == "saved_index" or snapshot.get("method") != "standalone_part"
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-fA-F]{64}", digest)):
        return None
    fields = ("configuration", "properties", "material", "mass_kg", "bbox_mm", "density_kg_m3",
              "feature_types", "feature_names", "model_dims", "texts")
    facts = [snapshot.get("configuration"), *(row.get(k) for k in fields)]
    return "solidworks", digest.lower(), hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).digest()


def build_draft(records: list[dict[str, Any]]) -> dict[str, Any]:
    # Retain all locations for model links even when they are one learning example.
    drawing_links = drawing_models(records)
    models = [r for r in records if r["kind"] in ("part", "assembly")]
    assemblies = [r for r in records if r["kind"] == "assembly"]
    distinct = {}
    for i, row in enumerate(records):
        distinct.setdefault(evidence_key(row) or i, row)
    records = list(distinct.values())
    items: list[dict] = []
    drawings = [r for r in records if r["kind"] == "drawing"]

    # ---- 出图习惯 ----
    gen_tol, gen_geo, ra, notes_counter = Counter(), Counter(), Counter(), Counter()
    note_files: dict[str, list[str]] = defaultdict(list)
    tol_files: dict[str, list[str]] = defaultdict(list)
    sheet_by_size: dict[str, Counter] = defaultdict(Counter)
    scales, view_counts, fit_counter, tol_kinds = Counter(), Counter(), Counter(), Counter()
    tolerance_issues = []
    for r in drawings:
        text = "\n".join(map(str, r.get("texts", [])))
        tolerance_text = drawing_tolerance_text(r)
        declarations = general_tolerances.declarations([tm.clean_mtext(tolerance_text)])
        for field in ("general_tolerance", "general_geometric_tolerance"):
            _, status = general_tolerances.outcomes(declarations, field)
            if status in ("invalid", "conflicting", "provisional"):
                tolerance_issues.append({"file": r["file"], "source": r["source"], "field": field, "status": status,
                                         "declarations": [row for row in declarations if row["field"] == field]})
        if g := tm.general_tolerance(tolerance_text):
            gen_tol[g] += 1
            tol_files[g].append(r["file"])
        if g := tm.general_geometric_tolerance(tolerance_text):
            gen_geo[g] += 1
            tol_files[g].append(r["file"])
        for v in set(tm.roughness_values(text)):
            ra[v] += 1
        for line in set(tm.technical_note_lines(r.get("drawing", {}).get("notes", []))):
            if len(line) <= 60 and not re.fullmatch(r"[\d.\s:×xX/Φφ±+-]+", line):
                notes_counter[line] += 1
                note_files[line].append(r["file"])
        record_fits = {f.get("pair") or f["zone"] for f in tm.fits(text)}
        d = r.get("drawing", {})
        for dim in d.get("dims", []):
            if dim.get("fit"):
                record_fits.add(dim["fit"])
            if dim.get("tol"):
                tol_kinds[dim["tol"]] += 1
        fit_counter.update(record_fits)
        sheets = d.get("sheets") or []
        linked_models = drawing_links.get(r.get("abs"), ())
        if sheets and len(linked_models) == 1:
            model = linked_models[0]
            if size_class := _bbox_class(model.get("bbox_mm")):
                sheet_by_size[f"{model['kind']} {size_class}"][sheets[0].get("size")] += 1
        for s in sheets:
            if s.get("scale"):
                scales[s["scale"]] += 1
        if d.get("views"):
            view_counts[len(d["views"])] += 1
    n = len(drawings)
    if gen_tol:
        (v, c), = _top(gen_tol, 1)
        _item(items, "drawing", "general_tolerance", v, c, n, tol_files[v], "auto",
              "生效后作为工程图 general_tolerance 默认值（spec 未写时）")
    if gen_geo:
        (v, c), = _top(gen_geo, 1)
        _item(items, "drawing", "general_geometric_tolerance", v, c, n, tol_files[v], "auto",
              "生效后作为工程图 general_geometric_tolerance 默认值")
    common_notes = [(line, c) for line, c in _top(notes_counter, 40) if c >= max(2, n * 0.05)]
    for i, (line, c) in enumerate(common_notes, 1):
        _item(items, "notes", f"note{i:02d}", line, c, n, note_files[line], "reference",
              "常用技术要求原文；AI 写 notes 时参考（按零件类型取舍，不自动加）")
    if ra:
        _item(items, "drawing", "roughness_values", [v for v, _ in _top(ra, 8)], sum(ra.values()), n, [], "reference",
              "常用粗糙度 Ra 值（按出现图纸数排序）")
    if fit_counter:
        _item(items, "drawing", "fits", [{"fit": k, "count": c} for k, c in _top(fit_counter, 15)],
              sum(fit_counter.values()), n, [], "reference", "常用配合/公差带")
    if tol_kinds:
        _item(items, "drawing", "tolerance_display", dict(tol_kinds), sum(tol_kinds.values()), n, [], "reference",
              "尺寸公差标注方式统计（bilateral=上下偏差，fit=只注代号，fit_with_tol=代号+偏差）")
    for size_class, counter in sorted(sheet_by_size.items()):
        (v, c), = _top(counter, 1)
        _item(items, "sheet", size_class, v, c, sum(counter.values()), [], "reference",
              f"该尺寸段常用图幅：{dict(counter)}")
    if scales:
        _item(items, "drawing", "scales", [s for s, _ in _top(scales, 8)], sum(scales.values()), n, [], "reference",
              "常用比例")

    # ---- 标题栏/属性 ----
    docs = [r for r in records if r["source"] in ("solidworks", "creo")]
    prop_names, prop_values = Counter(), defaultdict(Counter)
    for r in docs:
        for k, v in r.get("properties", {}).items():
            prop_names[k] += 1
            prop_values[k][v] += 1
    if docs:
        _item(items, "properties", "names", [k for k, c in _top(prop_names, 30) if c >= max(2, len(docs) * 0.2)],
              len(docs), len(docs), [], "reference", "常填的自定义属性（标题栏/明细表字段）")
        for k, values in prop_values.items():
            (v, c), = _top(values, 1)
            if prop_names[k] >= 5 and c / prop_names[k] >= 0.8 and len(v) <= 40 and not re.search(r"\d{4}[-/.]\d", v):
                _item(items, "title_block", k, v, c, prop_names[k], [], "auto",
                      "几乎所有文件都填同一值；生效后作为工程图标题栏默认值")

    # ---- 设计惯例 ----
    mats, mat_files, heat, chamfers, fillets, codes, code_files = (Counter(), defaultdict(list), Counter(), Counter(),
                                                                    Counter(), Counter(), defaultdict(list))
    for r in records:
        props = r.get("properties", {})
        text = "\n".join(map(str, r.get("texts", [])))
        found = []
        if r.get("material"):
            found.append(tm.normalize_material(r["material"]))
        elif m := pick(props, MATERIAL_KEYS):
            found.append(tm.normalize_material(m))
        elif r["kind"] == "drawing":
            found.extend(tm.materials(text)[:1])
        for m in found:
            mats[m] += 1
            mat_files[m].append(r["file"])
        for h in set(tm.heat_treatments(text)):
            heat[h] += 1
        chamfers.update(tm.chamfer_notes(text))
        fillets.update(tm.fillet_notes(text))
        if code := pick(props, CODE_KEYS):
            shape = tm.code_shape(code)
            codes[shape] += 1
            code_files[shape].append(code)
        for d in r.get("model_dims", []):
            feat = str(d.get("feature") or "")
            if re.search(r"倒角|Chamfer", feat, re.I) and d.get("unit") != "deg":
                chamfers[round(float(d["value"]), 2)] += 1
            elif re.search(r"圆角|Fillet", feat, re.I):
                fillets[round(float(d["value"]), 2)] += 1
    if mats:
        _item(items, "design", "materials", [{"material": k, "count": c} for k, c in _top(mats, 15)],
              sum(mats.values()), len(records), [], "reference", "常用材料（零件属性、模型材料和图纸标题栏）")
    if heat:
        _item(items, "design", "heat_treatments", [{"text": k, "count": c} for k, c in _top(heat, 12)],
              sum(heat.values()), len(records), [], "reference", "常用热处理/表面处理")
    if chamfers:
        _item(items, "design", "chamfers", [k for k, _ in _top(chamfers, 6)], sum(chamfers.values()), len(records), [],
              "reference", "常用倒角 C 值")
    if fillets:
        _item(items, "design", "fillets", [k for k, _ in _top(fillets, 6)], sum(fillets.values()), len(records), [],
              "reference", "常用圆角 R 值")
    if codes:
        (shape, c), = _top(codes, 1)
        _item(items, "design", "part_no_format", shape, c, sum(codes.values()), code_files[shape], "reference",
              "零件编号格式（9=数字，A=字母）；AI 起 part_no 时照此格式")

    _library_items(items, models, assemblies)
    stats = Counter(f"{r['source']}:{r['kind']}" for r in records)
    return {"version": 1, "records": len(records), "by_type": dict(stats), "items": items,
            "tolerance_issues": tolerance_issues}


def report(draft: dict[str, Any]) -> str:
    lines = ["# 现有项目学习报告", "",
             f"共 {draft['records']} 个文件：" + "，".join(f"{k} {v}" for k, v in sorted(draft["by_type"].items())), "",
             "下面每条都还没生效。确认方式：在 draft.yaml 里把要采用的条目改成 `enabled: true`，"
             "再运行 `cadmcp learn approve`；或 `cadmcp learn approve --ids 条目id,...`。", "",
             "applies=auto 的条目生效后会直接影响平台默认值（未注公差、标题栏固定字段、标准件库）；"
             "applies=reference 的只给 AI 写 spec 时参考。", ""]
    titles = {"drawing": "出图习惯", "sheet": "图幅选择（按模型最大尺寸）", "notes": "常用技术要求",
              "title_block": "标题栏固定值", "properties": "自定义属性", "design": "设计惯例", "library": "标准件/外购件候选"}
    for cat, title in titles.items():
        rows = [i for i in draft["items"] if i["category"] == cat]
        if not rows:
            continue
        lines += [f"## {title}", "", "| 条目 | 值 | 支持度 | 生效方式 | 说明 |", "|---|---|---|---|---|"]
        for i in rows:
            value = i["value"]
            if isinstance(value, dict) and "code" in value:
                value = f"{value['title']}（{value['category']}）"
            text = str(value).replace("|", "\\|")
            if len(text) > 80:
                text = text[:77] + "..."
            lines.append(f"| `{i['id']}` | {text} | {i['support']}/{i['of']} | {i['applies']} | {i['note']} |")
        lines.append("")
    if issues := draft.get("tolerance_issues"):
        lines += ["## 原图未注公差待审", "", f"共 {len(issues)} 项，完整原文见 draft.yaml 的 tolerance_issues。",
                  "", "| 文件 | 字段 | 问题 | 原图记录 |", "|---|---|---|---|"]
        for issue in issues[:20]:
            raw = "、".join(dict.fromkeys(row["value"] for row in issue["declarations"]))
            lines.append(f"| {issue['file']} | {issue['field']} | {issue['status']} | {raw} |")
        lines.append("")
    return "\n".join(lines)
