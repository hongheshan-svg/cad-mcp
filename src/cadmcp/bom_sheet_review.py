"""Compare assembly BOM rows to the actual referenced part sheets in a review."""
import re
from collections import Counter, defaultdict


def _same_file(path, expected, *drawings):
    return (isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected)
            and all(d[k].get("native_sha256", {}).get(path) == expected
                    for d in drawings for k in ("native", "pdf")))


def _title_matches(sheet, field, value):
    if not value:
        return False
    quantity = field == "Quantity"
    if quantity and not re.fullmatch(r"[1-9][0-9]*", value):
        return False
    evidence = Counter()
    for source, key in (("native", "title_metadata_cells"), ("pdf", "title_metadata_print_checks")):
        cells = [c for c in sheet[source].get(key, ()) if c.get("property") == field]
        if not cells:
            return False
        for cell in cells:
            if quantity:
                # The drawing property is numeric. A fixed unit may share its cell.
                text = (cell.get("text") or "").split()
                if (cell.get("native_value") != value or text not in ([value], [value, "pcs"], ["单台用量", value, "pcs"])
                        or cell.get("link") != '$PRP:"Quantity"'
                        or not all(cell.get(k) for k in ("page", "sheet", "name"))):
                    return False
                key_id = (cell["page"], cell["sheet"], cell["name"], tuple(cell.get("bounds_mm", ())), tuple(text))
                if source == "pdf":
                    if cell.get("status") != "verified" or (cell.get("printed") or "").split() != text:
                        return False
                    evidence[key_id] -= 1
                else:
                    evidence[key_id] += 1
                continue
            keys = ["text", "native_value"]
            if source == "pdf":
                if cell.get("status") != "verified":
                    return False
                keys.append("printed")
            if any((cell.get(k) or "").split() != value.split() for k in keys):
                return False
    return not any(evidence.values())


def bom_sheet_review(report):
    """Emit review evidence only. Multi-model sheets require manual identification."""
    sheets = defaultdict(list)
    by_file = defaultdict(list)
    for drawing in report.get("drawings", ()):
        pdf = drawing["pdf"]
        path = pdf.get("drawing_file")
        if path and drawing["native"]["status"] == pdf["status"] == "verified":
            by_file[path].append(drawing)
            refs = pdf.get("loaded_native_references", {}).get(path, ())
            if len(refs) == 1:
                sheets[refs[0]].append(drawing)

    for assembly in report.get("assemblies", ()):
        for bom in assembly.get("boms", ()):
            proof = bom.get("drawing_bom_verification") or {}
            rows = proof.get("rows", ())
            if bom.get("status") != "verified" or not rows:
                continue
            prefix = f"{assembly['name']} 明细表"
            owners = by_file.get(proof.get("file"), [])
            model = assembly.get("file")
            if (len(owners) != 1 or proof.get("file") != bom.get("drawing")
                    or owners[0] not in sheets[model]
                    or not _same_file(model, bom.get("native_sha256", {}).get(model), owners[0])
                    or not _same_file(proof["file"], proof.get("sha256"), owners[0])):
                yield f"{prefix}与装配图的版本关联待核"
                continue
            matched = 0
            materials = 0
            quantities = 0
            observed_rows = sum(type(row.get("qty")) is int and row["qty"] > 0 for row in rows)
            for row in rows:
                path = row.get("file")
                candidates = sheets.get(path, [])
                label = f"{prefix}第 {row['item']} 项 {row['part_no']}"
                if not candidates:
                    yield f"{label} 缺少已复核的单模型配套图，核对供图范围"
                    continue
                digest = bom.get("native_sha256", {}).get(path)
                for sheet in candidates:
                    if not _same_file(path, digest, owners[0], sheet):
                        yield f"{label} 与 {sheet['name']} 引用的模型文件摘要不一致或缺失"
                    elif not _title_matches(sheet, "PartNo", row["part_no"]):
                        yield f"{label} 与 {sheet['name']} 的标题栏图号待核"
                    elif not _title_matches(sheet, "Description", row.get("title")):
                        yield f"{label} 与 {sheet['name']} 的标题栏名称待核"
                    else:
                        continue
                    break
                else:
                    matched += 1
                    qty = row.get("qty")
                    if type(qty) is int and qty > 0:
                        if all(_title_matches(sheet, "Quantity", str(qty)) for sheet in candidates):
                            quantities += 1
                        elif not any(cell.get("property") == "Quantity" for sheet in candidates
                                     for cell in sheet["native"].get("title_metadata_cells", ())):
                            yield f"{label} 明细用量 {qty}，配套图未回读到关联数量栏"
                        else:
                            yield f"{label} 明细用量 {qty}，配套图数量或打印证据不同，核对单台与批量口径"
                    if not (row.get("material") or "").strip():
                        yield f"{label} 明细表材料为空，材料待核"
                    elif all(_title_matches(sheet, "Material", row["material"]) for sheet in candidates):
                        materials += 1
                    else:
                        yield f"{label} 配套图原生或打印标题栏材料缺失或不一致，材料待核"
            if observed_rows:
                yield f"{prefix}与配套图原生和打印标题栏数量一致 {quantities}/{len(rows)} 项，按本表用量比对"
            yield f"{prefix}与配套图核对 {matched}/{len(rows)} 项，按模型文件摘要、原生与打印标题栏图号及名称比对"
            yield f"{prefix}与配套图原生和打印标题栏材料一致 {materials}/{len(rows)} 项"
