"""Render a portable index for the work drawings and their review evidence."""
import re
from contextlib import closing
from html import escape
from pathlib import Path


def build_previews(session, result: dict) -> dict:
    """Snapshot only a completed build's last print, after any native balloon repair."""
    import shutil
    import tempfile
    from .changeset import _sha256

    inspection = result["drawing_pdf_inspection"]
    if (not result.get("ok") or not result["rules"]["passed"]
            or result["regen"]["status"] not in ("ok", "warnings")):
        return dict(status="build_not_passed", pages=[])
    source = Path(result["drawing_pdf"])
    native = Path(result["file"])
    digest = inspection["sha256"]
    count = inspection.get("page_count")
    if (source != Path(inspection["file"]) or source.suffix.lower() != ".pdf"
            or (count is not None and (type(count) is not int or count < 1))
            or not re.fullmatch("[a-f0-9]{64}", digest)
            or any(p.is_symlink() or p.resolve().parent != session.work.resolve() for p in (source, native))
            or not native.is_file() or _sha256(source) != digest):
        raise ValueError("inconsistent final drawing print")
    model = _sha256(native)
    session.out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".print-", dir=session.out) as tmp:
        stage = Path(tmp)
        snapshot = stage / "001.pdf"
        shutil.copyfile(source, snapshot)
        rows = render_verified_pdf(snapshot, result["name"], digest, count)
        if _sha256(native) != model or _sha256(source) != digest:
            raise ValueError("drawing changed while preparing preview")
        final = session.out / stage.name[1:]
        stage.rename(final)
    return dict(status="build_snapshot", native_sha256=model, production_release=False,
                repaired_items=inspection.get("verified_leader_moves", {}).get("items", []),
                pages=[dict(r, file=str(final / r["file"]), pdf=str(final / r["pdf"])) for r in rows])


def render_sheet_previews(stage: Path, drawings: list[dict]) -> list[dict]:
    """Render one verified page at a time, in a private review staging directory."""
    previews = []
    for row in drawings:
        native, pdf = row["native"], row["pdf"]
        if native["status"] != "verified" or native.get("dangling") or pdf["status"] != "verified":
            continue
        count = pdf.get("page_count")
        if type(count) is not int or count < 1:
            continue
        filename = pdf["file"]
        if not re.fullmatch(r"[0-9]{3,}\.pdf", filename):
            raise ValueError("unexpected staged drawing PDF name")
        previews.extend(render_verified_pdf(stage / filename, row["name"], pdf["sha256"], count))
    return previews


def render_verified_pdf(source: Path, name: str, digest: str, count: int | None) -> list[dict]:
    """Render a known output in its private directory without overwriting existing pages."""
    import pypdfium2 as pdfium

    from .changeset import _sha256
    from .pdf_delivery import _PDFIUM_LOCK

    previews = []
    filename = source.name
    if source.is_symlink() or _sha256(source) != digest:
        raise ValueError("drawing PDF changed before preview")
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(source)) as document:
        # A part's initial print inspection can carry only title and note evidence.
        if count is None:
            count = len(document)
        if count < 1 or len(document) != count:
            raise ValueError("drawing PDF page count changed before preview")
        for i in range(count):
            target = source.parent / f"{source.stem}-p{i+1:03}.png"
            with closing(document[i]) as page:
                scale = 1440 / max(page.get_size())
                with closing(page.render(scale=scale)) as bitmap, closing(bitmap.to_pil()) as image:
                    with target.open("xb") as stream:
                        image.save(stream, format="PNG")
            previews.append(dict(name=name, page=i+1, pdf=filename, pdf_sha256=digest,
                                 file=target.name, sha256=_sha256(target)))
    if _sha256(source) != digest:
        raise ValueError("drawing PDF changed during preview")
    return previews


def _preview_gallery(previews):
    if not previews:
        return ""
    cards = []
    for item in previews:
        label = escape(f"{item['name']} · 第 {item['page']} 页")
        cards.append(f'<a href="{escape(item["pdf"])}#page={item["page"]}">'
                     f'<img loading="lazy" src="{escape(item["file"])}" alt="{label}">{label}</a>')
    return '<h2>图纸预览</h2><p>点击预览查看对应 PDF 页。尺寸及公差请查原图。</p><div class="sheets">' + "".join(cards) + "</div>"


GATES = {
    "source_reviews_clear": "登记模型的原图复核项已清空",
    "has_models": "登记模型或变更记录",
    "edits_ok": "原生修改检查",
    "regen_ok": "模型与图纸重建",
    "rules_no_error": "零件与装配规则",
    "drawings_no_error": "工程图规则",
    "every_part_has_drawing": "零件出图覆盖",
    "mounting_coverage": "按项目独立清单核对安装位与配置",
}
STATUS = {"verified": "通过", "failed": "待处理", "unsupported": "目标不支持此校验", "skipped": "未生成",
          "incomplete": "待复核"}
_TITLE_PLACEHOLDERS = {
    "图样代号": ('$PRPSHEET:"代号"', '$PRP:"PartNo"'),
    "图样名称": ('$PRPSHEET:"名称"', '$PRP:"Description"'),
}


def _review_input_match(expected: dict[Path, str], checked: dict[Path, str]) -> dict:
    if not expected:
        return {"status": "historical"}
    changed = sorted(str(path) for path, digest in expected.items() if path in checked and checked[path] != digest)
    unmeasured = sorted(str(path) for path in expected if path not in checked)
    return {"status": "changed" if changed else "incomplete" if unmeasured else "matched",
            "changed_files": changed, "unmeasured_files": unmeasured}


def edit_review_evidence(edit: dict, work: Path, checked: dict[Path, str], pdfs: dict[Path, str]) -> dict:
    """Preserve edit-time outcomes and relate them to the verified inputs of this package."""
    keys = ("file", "description", "findings", "edits", "diff", "saved_edit_verification")
    result = {key: edit[key] for key in keys if key in edit}
    refreshed = []
    history = list(edit.get("refreshed", ()))
    if (repair := edit.get("drawing_repair_pdf")) and not any(row["file"] == edit["file"] for row in history):
        history.append({"file": edit["file"], **repair})
    for row in history:
        entry = {key: row[key] for key in ("file", "previous_file", "status", "errors", "warnings", "dangling",
                                          "annotation_references_verified_after_save") if key in row}
        if printing := row.get("pdf_inspection"):
            entry["pdf_page_count"] = printing.get("page_count")
            entry.setdefault("status", "pdf_exported")
            if checks := printing.get("ordinate_print_checks"):
                entry["ordinate_print_checks"] = checks
        file = work / row["file"]
        if pdf := pdfs.get(file):
            entry["current_pdf"] = pdf
        expected = {work / relative: digest for relative, digest in row.get("pdf_native_sha256", {}).items()}
        if file in expected:
            expected.update((Path(path), digest) for path, digest in row.get("pdf_external_sha256", {}).items())
        else:
            expected.clear()
        entry["input_match"] = _review_input_match(expected, checked)
        refreshed.append(entry)
    if refreshed:
        result["refreshed"] = refreshed
    assemblies = {}
    for name, proof in edit.get("assembly_verification", {}).items():
        after = proof["after"]
        expected = {Path(file): digest for file, digest in after["references"].items()}
        expected[Path(after["file"])] = after["sha256"]
        assemblies[name] = {**proof, "input_match": _review_input_match(expected, checked)}
    if assemblies:
        result["assembly_verification"] = assemblies
    return result


def _edit_outcomes_html(edits: list[dict], table) -> str:
    def inputs(match):
        labels = {"matched": "与当前复核快照相符", "changed": "输入已有变化", "incomplete": "部分输入待核",
                  "historical": "改版时的记录"}
        shown = labels[match["status"]]
        for field, title in (("changed_files", "变化文件"), ("unmeasured_files", "待核文件")):
            if paths := match.get(field):
                files = "".join(f"<li>{escape(path)}</li>" for path in paths)
                shown += f"<details><summary>{title} {len(paths)} 份</summary><ul>{files}</ul></details>"
        return shown

    refreshed, assemblies = [], []
    statuses = {"ok": "重建通过", "warnings": "重建有提示", "errors": "重建待处理", "pdf_exported": "改版 PDF 已核对"}
    for edit in edits:
        driver = escape(edit["file"])
        for row in edit.get("refreshed", ()):
            name = escape(row["file"])
            if pdf := row.get("current_pdf"):
                name += f' · <a href="{escape(pdf)}">当前 PDF</a>'
            notes = [statuses.get(row.get("status"), "记录待核")]
            if pages := row.get("pdf_page_count"):
                notes.append(f"改版 PDF {pages} 页")
            if row.get("annotation_references_verified_after_save"):
                notes.append("标注关联已核对")
            for check in row.get("ordinate_print_checks", ()):
                location = f"{check['sheet']} {check['view']} {check['name']}"
                if check["status"] == "verified":
                    notes.append(f"{location} 印字 {check['printed']} 已核对")
                else:
                    notes.append(f"{location} 印字待复核")
            if count := row.get("dangling"):
                notes.append(f"悬空标注 {count} 个")
            notes.extend(map(str, (*(row.get("errors") or ()), *(row.get("warnings") or ()))))
            refreshed.append(f"<tr><td>{driver}</td><td>{name}</td><td>{escape(' · '.join(notes))}</td>"
                             f"<td>{inputs(row.get('input_match', {'status': 'historical'}))}</td></tr>")
        for name, proof in edit.get("assembly_verification", {}).items():
            before, after = (len(proof[version]["interferences"]) for version in ("before", "after"))
            assemblies.append(f"<tr><td>{driver}</td><td>{escape(name)}</td><td>{before}</td><td>{after}</td>"
                              f"<td>{inputs(proof.get('input_match', {'status': 'historical'}))}</td></tr>")
    return (("<h2>改版更新结果</h2>" + table(refreshed, ("修改文件", "更新文件", "改版时检查", "输入快照核对"), "")) if refreshed else "") + (
        ("<h2>改版干涉对照</h2>" + table(assemblies, ("修改文件", "装配", "改前干涉", "改后干涉", "输入快照核对"), "")) if assemblies else "")


def _interference_comparison_html(assemblies, table):
    from .design_review import interference_summary

    if not assemblies:
        return ""
    summaries, regions = [], []
    for row in assemblies:
        name = escape(row["name"])
        before = escape(row["before_configuration"] or "待核对")
        after = escape(row["after_configuration"] or "待核对")
        summaries.append(f"<tr><td>{name}</td><td>{before}</td><td>{after}</td>"
                         f"<td>{interference_summary(row)}</td></tr>")
        for key, phase in (("before_only", "仅改前"), ("after_only", "仅改后")):
            for region in row.get(key, ()):
                labels = []
                for part, path in zip(region["components"], region["component_paths"], strict=True):
                    labels.append(escape(part) + (" · " + "/".join(map(str, path)) if path else ""))
                center = ", ".join(map(str, region["centroid_mm"]))
                box = ", ".join(map(str, region["body_box_mm"]))
                regions.append(f"<tr><td>{name}<br>{phase}</td><td>{'<br>'.join(labels)}</td>"
                               f"<td>{region['volume_mm3']}</td><td>{center}</td><td>{box}</td>"
                               f"<td>{region['count']}</td></tr>")
    return ("<h3>装配干涉逐处对照</h3><p>按各版装配坐标系对照同一实例对的重叠体积、形心和外接盒。"
            "核对构型和坐标基准后再判断原因。读数相同仍需复核配合与碰撞。</p>"
            + table(summaries, ("装配", "改前构型", "改后构型", "对照结果"), "")
            + (table(regions, ("装配与版本", "实例", "单处体积 mm³", "形心 mm", "外接盒 mm", "处数"), "")
               if regions else ""))


def _comparison_html(comparison: dict, table) -> str:
    def link(file, text, status):
        if not file:
            return STATUS.get(status, "无对应图纸")
        return f'<a href="{escape(file)}">{text}</a> · {STATUS.get(status, "未核对")}'

    def reading(value):
        if value is None:
            return "—"
        if "assembly" in value:
            return f'{escape(value["assembly"])}<br>构型 {escape(value["configuration"] or "未回读")}'
        if "qty" in value:
            labels = {"item": "序号", "qty": "数量", "title": "名称", "material": "材料", "displayed_label": "图上字样"}
            fields = [escape(f"{label} {value[key]}") for key, label in labels.items() if value.get(key) not in (None, "")]
            if file := value.get("file"):
                fields.append(f'<span title="{escape(file)}">{escape(Path(file).name)}</span>')
            return " · ".join(fields)
        if "text" in value or "shaft_control" in value:
            shown = escape(value.get("text") or value.get("shaft_control") or "（空白）")
            scopes = {"PRP": "图纸属性", "PRPSHEET": "图页模型属性", "PRPVIEW": "视图模型属性", "PRPMODEL": "附着组件属性"}
            links = [escape(f"{scopes.get(link['scope'], link['scope'])} · {link['name']}")
                     for link in value.get("property_links", ())]
            return "<br>".join([shown, *links])
        labels = {"value_mm": ("", " mm"), "value_deg": ("", "°"), "planned_mm": ("规格 ", " mm"),
                  "measured_mm": ("实测 ", " mm")}
        parts = []
        if kind := value.get("kind"):
            parts.append({"linear": "线性尺寸", "ordinate": "坐标尺寸", "diameter": "直径",
                          "angular": "角度", "chamfer": "倒角"}.get(kind, kind))
        for key, (prefix, unit) in labels.items():
            if value.get(key) is not None:
                parts.append(f"{prefix}{format(value[key], '.6f').rstrip('0').rstrip('.')}{unit}")
        if "coordinates_mm" in value:
            coordinates = "、".join(format(number, ".6f").rstrip("0").rstrip(".") for number in value["coordinates_mm"])
            parts.append(f"{coordinates} mm")
        if limits := value.get("diameter_tolerance"):
            deviations = limits.get("lower"), limits.get("upper")
        else:
            deviations = value.get("deviations_mm", ())
        for label, deviation in zip(("上偏差", "下偏差"), reversed(deviations)):
            if deviation is not None:
                text = f"{deviation:+.10f}".rstrip("0").rstrip(".") if deviation else "0"
                parts.append(f"{label} {text} mm")
        if tolerance_type := value.get("tolerance_type"):
            parts.append({"symmetric": "对称公差", "bilateral": "双向公差"}.get(tolerance_type, tolerance_type))
        precision = value.get("diameter_tolerance_precision", value.get("tolerance_precision"))
        if precision is not None:
            parts.append(f"偏差 {precision} 位小数")
        if value.get("nominal_precision") is not None:
            parts.append(f"标称尺寸 {value['nominal_precision']} 位小数")
        if value.get("hole_count") is not None:
            parts.append(f"孔数 {value['hole_count']}")
        if "associative" in value:
            parts.append("已关联" if value["associative"] else "无原生关联")
        if value.get("nominal") is False:
            parts.append("标称显示待核")
        parts.extend(value[key] for key in ("prefix", "suffix") if value.get(key))
        return escape(" · ".join(parts))

    drawings, differences = [], []
    labels = {"dimension": "尺寸", "sheet_metal_dimension": "孔坐标与展开尺寸", "note": "注释",
              "bom": "装配明细表", "bom_configuration": "明细表装配及构型"}
    property_changes = {"binding_changed": "属性关联表达式变化", "last_saved_date_link": "链接到上次保存日期"}
    for row in comparison["drawings"]:
        name = escape(row["name"])
        before = link(row["before_pdf"], "改前 PDF", row["before_native_status"])
        after = link(row["after_pdf"], "改后 PDF", row["after_native_status"])
        if row["status"] == "matched":
            count = sum(change.get("count", 1) for change in row["changes"])
            summary = f"{count} 处审图变化"
            if row.get("native_file_changed"):
                summary += " · 原生文件已变化"
            if row.get("bom_compared"):
                summary += " · 已对照装配明细表"
            if row["unavailable"]:
                summary += " · 待单独核对" + "、".join(labels[kind] for kind in row["unavailable"])
            if row.get("note_property_links_available") is False:
                summary += " · 属性关联待核"
        else:
            summary = "新增工程图" if row["status"] == "added" else "移除工程图"
        drawings.append(f"<tr><td>{name}</td><td>{before}</td><td>{after}</td><td>{summary}</td></tr>")
        for change in row["changes"]:
            position = " · ".join(str(change[key]) for key in ("sheet", "view", "id") if change[key] is not None)
            if change["kind"] == "sheet_metal_dimension":
                role = {"front": "主视图", "back": "后视图", "left": "左视图", "right": "右视图", "top": "俯视图",
                        "bottom": "仰视图", "flat_pattern": "展开图"}.get(change["view"], change["view"])
                ref = str(change["id"])
                feature = {"flat_w": "展开宽度", "flat_h": "展开长度"}.get(ref, ref)
                if ref.startswith("ord:"):
                    feature = f"{ref.rsplit('.', 1)[-1].upper()} 向坐标"
                elif ref.startswith("flat_bend"):
                    feature = f"折弯线 {int(ref.removeprefix('flat_bend')) + 1} 定位"
                position = f"{role} · {feature}"
            label = property_changes.get(change.get("property_change"), labels[change["kind"]])
            item = " · ".join(filter(None, (label, position)))
            if change.get("count", 1) > 1:
                item += f"（{change['count']} 处）"
            differences.append(f"<tr><td>{name}</td><td>{escape(item)}</td><td>{reading(change['before'])}</td>"
                               f"<td>{reading(change['after'])}</td></tr>")
    baseline = escape(comparison["baseline"])
    return (f'<h2>改前与改后</h2><p><a href="{baseline}">改前检查证据</a></p>'
            + table(drawings, ("图名", "改前", "改后", "对照结果"), "没有可对照的工程图。")
            + (table(differences, ("图名", "项目与位置", "改前读数", "改后读数"), "") if differences else "")
            + _interference_comparison_html(comparison.get("assembly_interferences"), table))


def _imported_sources_html(assemblies: list[dict], table) -> str:
    labels = {"matches_import": "与导入快照一致", "matches_rebound_import": "与重绑后的导入基线一致",
              "workspace_changed": "工作模型已修改", "snapshot_changed": "导入快照已变化", "snapshot_unavailable": "导入快照待核"}
    rows = []
    for assembly in assemblies:
        for bom in assembly["boms"]:
            for source in bom.get("imported_sources", ()):
                name = escape(assembly["name"])
                if drawing := bom.get("drawing"):
                    name += f"<br>{escape(Path(drawing).name)}"
                working = escape(source["file"])
                if config := source["configuration"]:
                    working += f"<br>构型 {escape(config)}"
                instances = "".join(f"<li>{escape(' / '.join(path))}</li>" for path in source["occurrence_paths"])
                items = "、".join(f"{row['item']} · {escape(row['part_no'])}" for row in source.get("drawing_items", ()))
                if items:
                    items = f"<br>图纸明细 {items}"
                rows.append(f"<tr><td>{name}</td><td>{working}</td><td>{escape(source['source_file'])}</td>"
                            f"<td><details><summary>{source['quantity']} 个实例</summary><ul>{instances}</ul></details>{items}</td>"
                            f"<td>{labels[source['status']]}</td></tr>")
    return ("<h2>装配明细引用的导入件</h2>" + table(rows, ("装配及工程图", "工作文件及构型", "导入原件", "明细实例", "快照对照"), "")) if rows else ""


def _parts_only_html(assemblies: list[dict], table) -> str:
    sections = []
    for assembly in assemblies:
        for report in assembly.get("parts_only", ()):
            title = escape(Path(report["drawing"]).name)
            if report["status"] == "failed":
                error = report["error"]
                message = " · ".join(filter(None, (error["message"], error.get("hint"))))
                sections.append(f"<h3>{title}</h3><p>{escape(message)}</p>")
                continue
            rows = [
                f"<tr><td>{r['item']}</td><td>{escape(r['label'])}</td><td>{r['drawing_qty']}</td>"
                f"<td>{r['active_qty']}</td><td>{r['assembly_matched_qty']}</td>"
                f"<td>{'已核对' if r['balloon_linked'] else '待核'}</td></tr>"
                for r in report["rows"]
            ]
            issues = []
            for finding in report["findings"]:
                kind = finding["kind"]
                if kind == "duplicate_part_number":
                    number = escape(finding["part_no"])
                    items = "、".join(map(str, finding["items"]))
                    issues.append(f"<li>图号 {number} 对应不同文件或构型，涉及序号 {items}。</li>")
                elif kind == "hidden_members_without_balloon":
                    issues.append(f"<li>序号 {finding['item']} 的有效实例均隐藏，序号关联待核。</li>")
                elif kind == "quantity_mismatch":
                    issues.append(f"<li>序号 {finding['item']} 图示 {finding['drawing_qty']}，有效实例 {finding['active_qty']}。</li>")
                elif kind == "duplicate_item_number":
                    issues.append(f"<li>明细序号 {finding['item']} 重复。</li>")
                elif kind in {"assembly_members_missing_from_table", "drawing_members_outside_assembly"}:
                    where = ("装配实例未出现在图纸明细中" if kind == "assembly_members_missing_from_table"
                             else f"序号 {finding['item']} 的实例在装配中待确认")
                    issues.append(f"<li>{where}，共 {sum(row['count'] for row in finding['members'])} 个。</li>")
            summary = (f"构型 {escape(report['configuration'])} · 匹配 {report['matched_occurrences']} / "
                       f"{report['assembly_leaf_count']} 个装配叶实例 · {STATUS[report['status']]}")
            workbook = escape(report["workbook"])
            sections.append(f'<h3>{title} · {escape(report["feature"])}</h3>'
                            f'<p>{summary} · <a href="{workbook}">仅零件明细对照</a></p>'
                            + (f"<ul>{''.join(issues)}</ul>" if issues else "")
                            + table(rows, ("序号", "明细标签", "图示数量", "表内有效实例", "匹配装配实例", "原生序号"), "没有明细行。"))
    return "<h2>工程图仅零件明细</h2>" + "".join(sections) if sections else ""


def _purchase_review_html(drawings: list[dict], table) -> str:
    reasons = {
        "different_text": "内容有差异", "value_missing_on_one_side": "一侧为空",
        "missing_printed_mass": "采购图重量栏为空", "ambiguous_printed_mass": "采购图重量或单位待核",
        "missing_model_mass": "模型重量缺失", "different_beyond_rounding": "差异超过显示精度",
        "printed_zero_for_nonzero_model": "采购图显示为零，模型有重量",
    }
    statuses = {
        "missing_source_metadata": "旧学习记录缺少文件信息，待重新核对",
        "native_source_changed": "导入的原生源文件与学习记录的文件信息有差异",
        "native_source_unavailable": "导入的原生源文件待核",
        "purchase_pdf_unavailable": "采购 PDF 待核",
    }
    fields = {"material": ("材料", "material", "material"),
              "surface_treatment": ("表面处理", "surface_treatment", "surface_treatment"),
              "mass": ("重量", "mass_text", "mass_kg")}
    sections = []
    for drawing in drawings:
        for review in drawing.get("historical_purchase_review", ()):
            reference = review["reference"]
            heading = escape(f"{reference['code']} · {reference['revision']}")
            if review["status"] not in {"source_matched", "revision_source_unverified"}:
                message = review.get("message", "")
                status = statuses[review["status"]]
                sections.append(f"<h3>{heading}</h3><p>{escape(' · '.join(filter(None, (status, message))))}</p>")
                continue
            artifact = review["purchase_pdf"]
            revision = reference.get("revision_evidence", {})
            note = ""
            if revision.get("basis") == "purchase_bom":
                source = revision.get("procurement", {})
                checked = review.get("revision_source", {})
                if checked.get("status") == "verified":
                    name = Path(source["file"]).name
                    note = escape(f"采购图版次格为空。已核对采购 BOM {name} 中「{source['sheet']}」第 {source['row']} 行登记的 {source['revision']}。")
                else:
                    heading += " · 版次待核"
                    note = escape(f"采购图版次格为空。{checked.get('message', '采购 BOM 的现存原件待核对。')}")
            elif revision.get("basis") == "linked_model_property":
                note = "当前版次来自原生模型属性，采购图版次待核。"
            rows = []
            for issue in reference.get("review_items", ()):
                label, purchased, modeled = fields[issue["field"]]
                mass_or_text = reference["native"][modeled]
                if modeled == "mass_kg" and mass_or_text is not None:
                    mass_or_text = f"{mass_or_text:g} kg"
                left = escape(reference["purchase"][purchased] or "（空白）").replace("\n", "<br>")
                right = escape(mass_or_text if mass_or_text is not None and mass_or_text != "" else "（空白）")
                reason = reasons.get(issue["reason"], issue["reason"])
                rows.append(f"<tr><td>{label}</td><td>{left}</td><td>{right}</td><td>{escape(reason)}</td></tr>")
            sections.append(f'<h3>{heading}</h3><p><a href="{escape(artifact["file"])}#page={artifact["page"]}">'
                            f'查看历史采购图第 {artifact["page"]} 页</a></p>'
                            + (f"<p>{note}</p>" if note else "")
                            + table(rows, ("栏位", "历史采购图", "历史原生模型回读", "待审项"), ""))
    return "<h2>历史采购图差异</h2>" + "".join(sections) if sections else ""


def _production_review_html(entries: list[dict], table) -> str:
    statuses = {
        "ambiguous_model_evidence": "同一路径有多条历史记录，待核对",
        "missing_source_metadata": "旧学习记录缺少文件信息，待重新核对",
        "native_source_unavailable": "导入的原生源文件待核",
        "native_source_changed": "导入的模型源文件与学习记录的文件信息有差异",
    }

    def cell(value):
        return escape("" if value is None else str(value))

    def purchase_row(code, row):
        file = cell(Path(row["file"]).name)
        location = f"{file}<br>{cell(row['sheet'])} · 第 {cell(row['row'])} 行"
        kind = "ECN" if row["type"] == "ecn" else "采购"
        revision = cell(row.get("revision"))
        if check := row.get("review"):
            revision += f"<br>图号为 {cell(check['drawing_code_revision'])} · 待核"
        quantity = row.get("quantity")
        shown = f"{quantity:g}" if isinstance(quantity, (int, float)) else cell(quantity)
        action = "<br>".join(filter(None, (cell(row.get("action")), cell(row.get("remarks")))))
        return (f"<tr><td>{cell(code)}</td><td>{kind}</td><td>{revision}</td>"
                f"<td>{shown} {cell(row.get('unit'))}</td><td>{action}</td><td>{location}</td></tr>")

    sections, seen = [], set()
    for entry in entries:
        for review in entry.get("historical_production_review", ()):
            model, status = review["model"], review["status"]
            key = model, status
            if key in seen:
                continue
            seen.add(key)
            if status != "source_matched":
                message = cell(" · ".join(filter(None, (statuses[status], review.get("message")))))
                sections.append(f"<h3>{cell(Path(model).name)}</h3><p>{message}</p>")
                continue

            reference = review["reference"]
            code = reference["drawing_code"]
            peers = reference.get("other_revisions", ())
            summary, instances = "", ""
            if usage := reference.get("assembly_usage"):
                summary = (f"<p>历史总装 {cell(Path(usage['assembly']).name)} · 构型 {cell(usage['configuration'])}"
                           f" · 启用实例 {len(usage['active_occurrences'])}"
                           f" · 按文件名匹配的压缩记录 {len(usage['suppressed_mentions_by_filename'])}</p>")
                occurrences = [f"<li>{label} · {cell(item['instance'])} · {cell(item['configuration'])}</li>"
                               for field, label in (("active_occurrences", "启用"), ("suppressed_mentions_by_filename", "压缩名称匹配"))
                               for item in usage[field]]
                if occurrences:
                    instances = f"<details><summary>查看历史实例路径</summary><ul>{''.join(occurrences)}</ul></details>"
            rows = [purchase_row(code, row) for row in reference["purchasing_rows"]]
            peer_rows = []
            for peer in peers:
                peer_code = peer["drawing_code"]
                rows.extend(purchase_row(peer_code, row) for row in peer["ecn_rows"])
                peer_rows.append(f"<tr><td>{cell(peer_code)}</td><td>{cell(Path(peer['file']).name)}</td>"
                                 f"<td>{cell(peer.get('active_count', '待核'))}</td>"
                                 f"<td>{cell(peer.get('suppressed_mentions_count', '待核'))}</td></tr>")
            summary += table(peer_rows, ("其他版次", "模型", "历史启用实例", "压缩名称匹配"), "") if peer_rows else ""
            purchases = table(rows, ("图号", "资料", "版本栏", "数量", "变更动作与备注", "原工作表"), "") if rows else ""
            interfaces = ""
            if evidence := reference.get("assembly_interface_evidence"):
                measurements = [f"<tr><td>{cell(row['label'])}</td><td>{cell(row['result'])}</td></tr>"
                                for row in evidence["measurements"]]
                review_items = "".join(f"<li>{cell(item)}</li>" for item in evidence.get("review_items", ()))
                interfaces = (f"<h4>历史装配接口量测</h4><p>{cell(Path(evidence['assembly']).name)}"
                              f" · 构型 {cell(evidence['configuration'])} · {cell(evidence['scope'])}</p>"
                              + table(measurements, ("项目", "读数"), "")
                              + (f"<ul>{review_items}</ul>" if review_items else ""))
            sections.append(f"<h3>{cell(Path(model).name)}</h3>" + summary + instances + purchases + interfaces)
    return "<h2>历史采购与变更记录</h2>" + "".join(sections) if sections else ""


def pending_native_drawings(drawings: list[dict]) -> list[str]:
    pending = []
    for drawing in drawings:
        native = drawing["native"]
        pdf = drawing["pdf"]
        bom_checks = pdf.get("bom_print_checks") or pdf.get("error", {}).get("details", {}).get("bom_print_checks", ())
        bom_content_issues = any(content.get("measurement_error") or any(cell["status"] != "verified"
                                 for cell in content.get("cells", ()))
                                 for content in (check.get("content", {}) for check in bom_checks))
        balloon_issues = any(check.get("outline_spacing", {}).get("overlaps")
                             or check.get("leader_conflicts")
                             or any(balloon["status"] != "clear"
                                    or balloon.get("printed_item", {}).get("status", "verified") != "verified"
                                    for balloon in check["balloons"])
                             for check in pdf.get("balloon_frame_print_checks", ()))
        note_issues = any(block["status"] != "verified" or block.get("layout_status") == "crossing"
                          or block.get("frame_status") == "outside_frame"
                          for key in ("technical_note_print_checks", "hole_note_print_checks", "ordinate_print_checks",
                                                                   "pocket_floor_finish_print_checks", "title_treatment_print_checks",
                                                                   "title_metadata_print_checks")
                          for block in pdf.get(key, ()))
        unlocated = sum(annotation.get("visible") is True and annotation.get("anchor_on_page") is None
                        for annotation in native.get("dangling_annotations", ()))
        if unlocated:
            native["unlocated_dangling_count"] = unlocated
        else:
            native.pop("unlocated_dangling_count", None)
        incomplete_native = drawing["basis"] == "native_file" and (
            native["status"] != "verified" or "dangling_annotations" not in native
            or not pdf.get("native_sheet_layout_verified")
        )
        check_failed = native.get("status") == "failed" or pdf.get("status") == "failed"
        if any(row["status"] != "clear" for row in pdf.get("through_hole_frame_checks", ())):
            check_failed = True
        if any(row["status"] != "clear" for row in pdf.get("leader_clearance_checks", ())):
            check_failed = True
        bom_layout_issues = any(check["status"] != "clear" for check in bom_checks)
        placeholders = [note for note in native.get("note_details", ())
                        if note.get("symbolic_text") in _TITLE_PLACEHOLDERS.get(
                            (note.get("text") or "").strip(' \t\r\n“”"'), ())]
        if placeholders:
            drawing["title_placeholders"] = placeholders
        else:
            drawing.pop("title_placeholders", None)
        if (drawing.get("plan_errors") or placeholders or check_failed or unlocated or balloon_issues or bom_content_issues or note_issues
                or incomplete_native or bom_layout_issues):
            pending.append(drawing["file"])
    return pending


def review_html(report: dict) -> str:
    def cell(value):
        return escape(str(value))

    def check(result):
        text = STATUS[result["status"]]
        if error := result.get("error"):
            text += f" · {error['message']}"
            if hint := error.get("hint"):
                text += f" · {hint}"
            if refs := error.get("details", {}).get("unresolved_references"):
                text += " · 未解析引用 " + "、".join(map(str, refs))
        return cell(text)

    def findings(owner, rows):
        return [
            f"<tr><td>{cell(owner)}</td><td>{cell(row['rule'])}</td><td>{cell(row['severity'])}</td>"
            f"<td>{cell(row['message'])}</td><td>{cell(row.get('fix') or '')}</td></tr>"
            for row in rows
        ]

    def missing_drawings(key):
        return [
            f"<tr><td>{cell(row.get('part_no') or '待核')}</td><td>{cell(row['name'])}</td><td>{cell(row['file'])}</td></tr>"
            for row in report.get(key, ())
        ]

    priorities = []
    for item in report.get("design_review", ()):
        facts = [cell(fact) for fact in item["evidence"]]
        summary = "<br>".join(facts[:3]) or "待补充依据"
        if len(facts) > 3:
            summary += f"<details><summary>另 {len(facts)-3} 项</summary>{'<br>'.join(facts[3:])}</details>"
        priorities.append(f"<tr><th scope='row'>{cell(item['title'])}</th><td>{summary}</td><td>{cell(item['action'])}</td></tr>")
    drawings, annotations, issues, hole_callouts, hole_diameters, balloon_issues = [], [], [], [], [], []
    missing_part_drawings = missing_drawings("missing_part_drawings")
    missing_assembly_drawings = missing_drawings("missing_assembly_drawings")
    delivery_rows = []
    if delivery := report.get("drawing_delivery"):
        for issue in delivery["issues"]:
            identity = issue.get("instance") or issue.get("drawing") or ""
            delivery_rows.append(f"<tr><td>{cell(issue.get('source', '项目'))}</td><td>{cell(identity)}</td>"
                                 f"<td>{cell(issue['reason'])}</td><td>{cell(issue.get('expected') or '—')}</td>"
                                 f"<td>{cell(issue.get('actual') or '—')}</td></tr>")
    coverage_rows = []
    for name, proof in report.get("mounting_coverage", {}).items():
        baseline = proof["baseline"]
        issues = [proof["error"]["message"]] if proof.get("error") else []
        for site in proof.get("sites", ()):
            if site["issues"]:
                item = site["required"]
                issues.append(f"{item['tap']} / {item['plate']} {item['entry_mm']} · {', '.join(site['issues'])}")
        if extra := proof.get("unexpected_declarations"):
            issues.append(f"另有 {len(extra)} 处未列入基线")
        if changed := proof.get("configuration_mismatches"):
            issues.append("实例配置不符 " + "、".join(changed))
        details = "<br>".join(map(cell, issues)) or ("通过" if proof["passed"] else "待处理")
        coverage_rows.append(f"<tr><td>{cell(name)}</td><td>{cell(baseline['source'])} {cell(baseline['revision'])}</td>"
                             f"<td>{proof.get('matched', 0)}/{len(baseline['required'])}</td><td>{details}</td></tr>")
    flat_dxfs = []
    for row in report.get("sheet_metal_dxfs", ()):
        link = f"<a href='{cell(row['file'])}'>展开 DXF</a>" if row["status"] == "verified" else ""
        units = "mm" if row.get("insertion_units") == 4 else ""
        flat_dxfs.append(f"<tr><td>{cell(row['name'])}</td><td>{link}</td><td>{units}</td>"
                         f"<td>{cell(row.get('geometry_entities', ''))}</td><td>{check(row)}</td></tr>")
    calculations = []
    binding_status = {"matched": "一致", "changed": "参数已变化", "unavailable": "本版参数待核"}
    for row in report.get("calculations", ()):
        label = cell(row["name"])
        result = check(row)
        details, selection = "", ""
        if row["status"] == "verified":
            label += f"<br><a href='{cell(row['file'])}'>计算书</a> · <a href='{cell(row['evidence'])}'>输入与结果</a>"
            selection = "<br>".join(f"{cell(key)} {cell(value)}" for key, value in row["selection"].items())
            details = "<br>".join(
                f"{cell(item['model'])} · {cell(item['parameter'])} · {cell(item['input'])} "
                f"计算用值 {cell(item['calculated'])} · 本版 {cell(item['current'] if item['current'] is not None else '待核')} "
                f"· {binding_status[item['status']]}" for item in row["parameter_checks"]
            ) or "待核对计算对应的机构参数"
            if row["warnings"]:
                result += "<br>" + "<br>".join(map(cell, row["warnings"]))
        calculations.append(f"<tr><td>{label}</td><td>{selection}</td><td>{details}</td><td>{result}</td></tr>")
    balloon_overlaps, balloon_labels, bom_cell_issues, technical_notes, leader_issues = [], [], [], [], []
    leader_moves = []
    hole_notes, section_floors, floor_finishes, floor_finish_print = [], [], [], []
    groove_widths = []
    edge_distances = []
    frame_edges = {"left": "左", "bottom": "下", "right": "右", "top": "上"}
    label_statuses = {"unmeasured": "字样待核", "missing": "圆圈内缺少序号", "mismatch": "印刷序号不一致"}
    cell_statuses = {"unmeasured": "字样待核", "missing": "单元格印刷空白", "mismatch": "印刷值不一致"}
    cell_fields = {"item": "序号", "qty": "数量", "part_no": "图号", "combined_label": "图号 / 名称",
                   "title": "名称", "material": "材料"}
    for row in report["drawings"]:
        pdf = row["pdf"]
        pdf_label = "查看 PDF（纸幅待核）" if pdf.get("native_sheet_layout_verified") is False else "查看 PDF"
        link = f'<a href="{cell(pdf["file"])}">{pdf_label}</a>' if pdf["status"] == "verified" else check(pdf)
        for ordinate in pdf.get("ordinate_print_checks", ()):
            location = f"{cell(ordinate['sheet'])} {cell(ordinate['name'])}"
            if ordinate["status"] == "verified":
                link += f' · <a href="{cell(pdf["file"])}#page={cell(ordinate["page"])}">{location} 印字 {cell(ordinate["printed"])}</a>'
            else:
                link += f" · {location} 印字待复核"
        depths = pdf.get("shaft_bore_depth_print_checks") or pdf.get("error", {}).get("details", {}).get("shaft_bore_depth_print_checks", ())
        for depth in depths:
            page = depth["page"]
            label = f"{depth['ref']} 深度 {depth['expected']} mm（第 {page} 页）"
            if depth["status"] == "verified" and pdf.get("file"):
                link += f' · <a href="{cell(pdf["file"])}#page={cell(page)}">{cell(label)}</a>'
            elif depth["status"] != "verified":
                shown = "印字叠印" if depth["status"] == "overlap" else "印字待复核"
                link += f" · {cell(label)} {shown}"
        if unmeasured_pages := sorted({check["page"] for check in pdf.get("bom_print_checks", ())
                                      if check["status"] == "unmeasured"}):
            link += f" · 明细表排版待核（第 {', '.join(map(str, unmeasured_pages))} 页）"
        for result in pdf.get("leader_clearance_checks", ()):
            if result["status"] == "clear":
                continue
            pair = {"overall": "序号引线与外形尺寸线", "boss": "凸台文字与视图轮廓",
                    "shoulder": "通孔引线与凸台圆边"}[result["kind"]]
            items = "、".join(map(str, result.get("items", ())))
            state = "冲突" if result["status"] == "conflict" else "待核"
            link += f' · {cell(result["ref"])} {pair}{state} {cell(items)}'
        for frame_result in pdf.get("through_hole_frame_checks", ()):
            if frame_result["status"] == "outside_frame":
                link += f' · {cell(frame_result["ref"])} 直通孔文字越框，内框净距 {cell(frame_result["frame_gap_mm"])} mm'
            elif frame_result["status"] == "view_edge_conflict":
                link += f' · {cell(frame_result["ref"])} 直通孔标注与视图轮廓冲突'
            elif frame_result["status"] != "clear":
                link += f' · {cell(frame_result["ref"])} 直通孔文字与内框位置待核'
        for title in pdf.get("title_treatment_print_checks", ()):
            page = title["page"]
            if title["status"] == "verified":
                label = f"表面处理 {title['printed']}"
            else:
                label = f"表面处理栏待复核，规格 {title['text']}"
            link += f' · <a href="{cell(pdf["file"])}#page={page}">{cell(label)}（第 {page} 页）</a>'
        metadata = pdf.get("title_metadata_print_checks") or pdf.get("error", {}).get("details", {}).get("title_metadata_print_checks", ())
        for title in metadata:
            page = title["page"]
            field = {"Project": "项目", "Quantity": "数量", "Weight": "重量", "Material": "材料"}.get(title["property"], title["property"])
            label = (f"{field} {title['printed']}" if title["status"] == "verified"
                     else f"{field}栏{cell_statuses[title['status']]}，规格 {title['text']}")
            if pdf.get("file"):
                link += f' · <a href="{cell(pdf["file"])}#page={page}">{cell(label)}（第 {page} 页）</a>'
            else:
                link += f" · {cell(label)}（第 {page} 页）"
        for block in pdf.get("technical_note_print_checks", ()):
            if block["status"] == "verified":
                continue
            page = block["page"]
            location = " · ".join(filter(None, (f"第 {page} 页", block.get("view"), block["name"])))
            source = f'<a href="{cell(pdf["file"])}#page={page}">{cell(row["name"])}</a>'
            entries = block.get("lines") or [{"status": "unmeasured", "expected": block["text"],
                                               "printed": "\n".join(block.get("printed_lines", ()))}]
            missing = "局部工艺说明漏印" if block.get("role") == "face_note" else "技术要求漏印"
            labels = {"missing": missing, "mismatch": "印刷文字有差异", "unmeasured": "字样待核"}
            for entry in entries:
                place = location + (f" · 注释第 {entry['line']} 行" if "line" in entry else "")
                status = labels[entry["status"]]
                if reason := block.get("measurement_error"):
                    status += f" · {reason}"
                native_text = cell(entry["expected"]).replace("\n", "<br>")
                printed_text = cell(entry["printed"]).replace("\n", "<br>")
                technical_notes.append(f"<tr><td>{source}</td><td>{cell(place)}</td><td>{native_text}</td>"
                                       f"<td>{printed_text}</td><td>{cell(status)}</td></tr>")
        for note in pdf.get("hole_note_print_checks", ()):
            crossing = note.get("layout_status") == "crossing"
            outside = note.get("frame_status") == "outside_frame"
            if note["status"] == "verified" and not crossing and not outside:
                continue
            page = note["page"]
            source = f'<a href="{cell(pdf["file"])}#page={page}">{cell(row["name"])}</a>'
            place = f"第 {page} 页 · {note['view']} · {note['name']}"
            label = {"missing": "孔说明漏印", "mismatch": "孔说明内容不同", "symbol_missing": "孔符号漏印",
                     "unmeasured": "字样或孔符号待核", "verified": "图线穿过孔说明"}[note["status"]]
            if outside:
                message = f"孔说明越过内框 {abs(note['frame_gap_mm']):.3f} mm"
                trial = note.get("page_hole_shift", {})
                if trial.get("status") == "trial":
                    dx = trial["shift_mm"]
                    direction = "右" if dx > 0 else "左"
                    message += f" · 仅按同页孔注试算向{direction}移 {abs(dx):.1f} mm，另查尺寸、引线和视图"
                elif trial.get("status") in ("vertical_overflow", "no_common_shift"):
                    message += " · 仅水平平移无法同时满足同页孔注边界"
                label = message if note["status"] == "verified" and not crossing else label + " · " + message
            if missing := [symbol["symbol"] for symbol in note.get("symbols", ()) if symbol["status"] == "missing"]:
                label += " · " + "、".join(missing)
            if reason := note.get("measurement_error"):
                label += f" · {reason}"
            hole_notes.append(f"<tr><td>{source}</td><td>{cell(place)}</td><td>{cell(note['text'])}</td>"
                              f"<td>{cell(note.get('printed', ''))}</td><td>{cell(label)}</td></tr>")
        for finish in pdf.get("pocket_floor_finish_print_checks", ()):
            if finish["status"] == "verified":
                continue
            page = finish["page"]
            source = f'<a href="{cell(pdf["file"])}#page={page}">{cell(row["name"])}</a>'
            place = f"第 {page} 页 · {finish['view']} · {finish['name']}"
            label = {"mismatch": "印刷 Ra 值有差异", "missing_leader": "引线漏印", "unmeasured": "引线或字样待核"}[finish["status"]]
            floor_finish_print.append(f"<tr><td>{source}</td><td>{cell(place)}</td><td>{cell(finish['ra_um'])}</td>"
                                      f"<td>{cell(finish.get('printed', ''))}</td><td>{cell(label)}</td></tr>")
        for table in pdf.get("bom_print_checks", ()):
            content = table.get("content", {})
            if error := content.get("measurement_error"):
                link += f"<details><summary>第 {table['page']} 页明细字样待核</summary>{cell(error)}</details>"
            for entry in content.get("cells", ()):
                if entry["status"] == "verified":
                    continue
                location = f"第 {table['page']} 页 · 第 {entry['row']} 行第 {entry['column']} 列"
                if entry["item"]:
                    location += f" · 序号 {entry['item']}"
                bom_cell_issues.append(
                    f'<tr><td><a href="{cell(pdf["file"])}#page={table["page"]}">{cell(row["name"])}</a></td>'
                    f"<td>{cell(location)}</td><td>{cell_fields[entry['field']]}</td>"
                    f"<td>{cell(entry['expected'])}</td><td>{cell(entry.get('printed', ''))}</td>"
                    f"<td>{cell_statuses[entry['status']]}</td></tr>"
                )
        if suppressed := pdf.get("suppressed_native_references"):
            omitted = [f"<li>{cell(Path(owner).name)} · {cell(Path(child).name)}</li>"
                       for owner, children in suppressed.items() for child in children]
            link += f"<details><summary>{len(omitted)} 项构型压缩引用</summary><ul>{''.join(omitted)}</ul></details>"
        native = row["native"]
        basis = "原生图纸回读" if row["basis"] == "native_file" else "规格与原生尺寸"
        status = check(native)
        if count := native.get("unlocated_dangling_count"):
            finding = f"待复核 · {count} 处可见悬空标注未定位"
            status = finding if native["status"] == "verified" else f"{status} · {finding}"
        elif row["basis"] == "native_file" and native["status"] == "verified" and "dangling_annotations" not in native:
            status += " · 悬空标注待核"
        if placeholders := row.get("title_placeholders"):
            evidence = []
            for note in placeholders:
                page = note.get("sheet")
                label = f"{cell(note.get('sheet_name') or page)} · {cell(note['text'])} · {cell(note.get('id', ''))}"
                if type(page) is int and pdf["status"] == "verified":
                    label = f'<a href="{cell(pdf["file"])}#page={page}">{label}</a>'
                evidence.append(f"<li>{label}</li>")
            status += f"<details><summary>标题栏占位文字待处理</summary><ul>{''.join(evidence)}</ul></details>"
        drawings.append(f"<tr><td>{cell(row['name'])}</td><td>{link}</td><td>{basis} · {status}</td></tr>")
        for frame in pdf.get("balloon_frame_print_checks", ()):
            if proposal := frame.get("leader_move_proposal"):
                for item, edit in zip(proposal["items"], proposal["proposed_edits"], strict=True):
                    x, y = edit["position_mm"]
                    leader_moves.append(
                        f'<tr><td><a href="{cell(pdf["file"])}#page={frame["page"]}">{cell(row["name"])}</a></td>'
                        f'<td>{cell(edit["sheet"])} · {cell(edit["view"])}</td>'
                        f'<td>{cell(item)} · {cell(edit["name"])}</td><td>{x:g}，{y:g}</td></tr>')
            for conflict in frame.get("leader_conflicts", ()):
                marks = "<br>".join(f"{cell(mark['item'])} · {cell(mark['sheet'])} · {cell(mark['view'])} · {cell(mark['name'])}"
                                    for mark in conflict["members"])
                reason = "两条引线交叉" if conflict["kind"] == "crossing" else "第一条引线穿入第二个序号圆"
                leader_issues.append(
                    f'<tr><td><a href="{cell(pdf["file"])}#page={frame["page"]}">{cell(row["name"])}</a></td>'
                    f"<td>{frame['page']}</td><td>{marks}</td><td>{reason}</td></tr>")
            for pair in frame.get("outline_spacing", {}).get("overlaps", ()):
                members = "<br>".join(f"{cell(mark['item'])} · {cell(mark['sheet'])} · {cell(mark['view'])} · {cell(mark['name'])}"
                                      for mark in pair["members"])
                balloon_overlaps.append(
                    f'<tr><td><a href="{cell(pdf["file"])}#page={frame["page"]}">{cell(row["name"])}</a></td>'
                    f"<td>{frame['page']}</td><td>{members}</td><td>{-pair['gap_mm']:g}</td></tr>"
                )
            for balloon in frame["balloons"]:
                printed_item = balloon.get("printed_item", {})
                if label_issue := label_statuses.get(printed_item.get("status")):
                    balloon_labels.append(
                        f'<tr><td><a href="{cell(pdf["file"])}#page={frame["page"]}">{cell(row["name"])}</a></td>'
                        f"<td>第 {frame['page']} 页 · {cell(balloon['sheet'])} · {cell(balloon['view'])}</td>"
                        f"<td>{cell(balloon['item'])} · {cell(balloon['name'])}</td>"
                        f"<td>{cell(printed_item.get('text', ''))}</td><td>{label_issue}</td></tr>"
                    )
                if balloon["status"] == "clear":
                    continue
                position = balloon["position_mm"]
                anchor = ", ".join(f"{axis:.2f}" for axis in position) if position is not None else "未定位"
                result = "圆圈或内框待量取"
                if balloon["status"] == "outside_frame":
                    result = f"越过{frame_edges[balloon['nearest_edge']]}内框 {-balloon['clearance_mm']:g} mm"
                balloon_issues.append(
                    f'<tr><td><a href="{cell(pdf["file"])}#page={frame["page"]}">{cell(row["name"])}</a></td>'
                    f"<td>第 {frame['page']} 页 · {cell(balloon['sheet'])} · {cell(balloon['view'])}</td>"
                    f"<td>{cell(balloon['item'])} · {cell(balloon['name'])}</td>"
                    f"<td>{anchor}</td><td>{result}</td></tr>"
                )
        for bore in native.get("hole_diameters", ()):
            upper, lower = (bore["diameter_tolerance"][side] for side in ("upper", "lower"))
            hole_diameters.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(bore['view'])}</td><td>{cell(bore['ref'])}</td>"
                f"<td>{cell(bore['value_mm'])}</td><td>{cell(f'{upper:+g}' if upper else '0')}</td>"
                f"<td>{cell(f'{lower:+g}' if lower else '0')}</td></tr>"
            )
        for span in native.get("edge_distances", ()):
            coords = " / ".join(f"({u:g}, {v:g})" for u, v in span["witness_points_mm"])
            distance = format(span["value_mm"], "g")
            if span.get("midplane"):
                coords = "孔轴至中分面 " + coords
            low, high = span["deviations_mm"]
            edge_distances.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(span['view'])}</td><td>{cell(span['ref'])}</td>"
                f"<td>{cell(coords)}</td><td>{cell(span['axis'].upper())} {cell(distance)}</td>"
                f"<td>{cell(f'{high:+g} / {low:+g}')}</td></tr>"
            )
        for width in native.get("groove_width_dimensions", ()):
            index = "xy".index(width["axis"])
            walls = " / ".join(f"{point[index]:g}" for point in width["witness_points_mm"])
            lower, upper = width["deviations_mm"]
            nominal = format(width["value_mm"], "g")
            groove_widths.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(width['view'])}</td><td>{cell(width['ref'])}</td>"
                f"<td>{cell(width['axis'].upper())} {cell(walls)}</td><td>{cell(nominal)}</td>"
                f"<td>{cell(f'{upper:+g} / {lower:+g}')}</td></tr>"
            )
        for floor in native.get("section_floor_dimensions", ()):
            lower, upper = floor["deviations_mm"]
            witness_heights = " / ".join(f"{point[2]:g}" for point in floor["witness_points_mm"])
            section_floors.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(floor['view'])}</td><td>{cell(floor['ref'])}</td>"
                f"<td>{cell(witness_heights)}</td><td>{cell(floor['value_mm'])}</td>"
                f"<td>{cell(f'{upper:+g} / {lower:+g}')}</td></tr>"
            )
        for finish in native.get("pocket_floor_finishes", ()):
            tip = ", ".join(f"{coordinate:.2f}" for coordinate in finish["leader_tip_mm"])
            floor_finishes.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(finish['view'])}</td><td>{cell(finish['ref'])}</td>"
                f"<td>{cell(finish['ra_um'])}</td><td>{cell(finish['floor_point_mm'][2])}</td><td>{tip}</td></tr>"
            )
        for callout in native.get("hole_callouts", ()):
            linked = "已关联" if callout["associative"] else "关联待复核"
            hole_callouts.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(callout['sheet'])} · {cell(callout['view'])}</td>"
                f"<td>{cell(callout['annotation'])} · {linked}</td>"
                f"<td>{cell(callout.get('position_mm', '未定位'))}</td></tr>"
            )
        details = native.get("error", {}).get("details", {})
        for annotation in native.get("dangling_annotations", details.get("dangling_annotations", ())):
            location = {True: "页内可见", False: "页外", None: "未定位"}[annotation.get("anchor_on_page")]
            if annotation.get("visible") is False:
                location = "已隐藏"
            annotations.append(
                f"<tr><td>{cell(row['name'])}</td><td>{cell(annotation.get('sheet') or '')}</td>"
                f"<td>{cell(annotation.get('view') or '')}</td><td>{cell(annotation.get('id') or '')}</td>"
                f"<td>{cell(annotation.get('position_mm') or '未定位')}</td><td>{location}</td></tr>"
            )
    for model in report["models"]:
        issues.extend(findings(model["name"], model["findings"]))
    for edit in report["edits"]:
        issues.extend(findings(edit["file"], edit["findings"]))

    assemblies, interference_rows = [], []
    for assembly in report.get("assemblies", ()):
        name = cell(assembly["name"])
        interference = assembly["interference"]
        summary = check(interference)
        if interference["status"] == "verified":
            summary = f"原生实体实测 · {interference['count']} 处干涉"
        elif interference.get("method") == "exact_with_placeholders":
            summary += " · 含占位件"
        elif interference.get("method"):
            summary += f" · {cell(interference['method'])}"
        if mounting := assembly.get("mounting"):
            if mounting["status"] == "verified":
                summary += f" · 安装位 {mounting['matched']}/{mounting['total']} 匹配"
            else:
                summary += f" · 安装位 {check(mounting)}"
        if insert := assembly.get("insert"):
            if insert["status"] == "verified":
                summary += f" · 嵌件贴底 {insert['matched']}/{insert['total']} 匹配"
            else:
                summary += f" · 嵌件贴底 {check(insert)}"
        for key, status in (("interferences", "已报告"), ("unconfirmed_interferences", "疑似干涉")):
            for row in interference.get(key, ()):
                parts = row.get("components") or (row.get("a", ""), row.get("b", ""))
                labels = "、".join(map(str, parts))
                volume = row.get("volume_mm3")
                shown = f"{volume:g}" if volume is not None else "待核"
                center = (row.get("location") or {}).get("centroid_mm")
                position = cell(", ".join(f"{coordinate:.2f}" for coordinate in center)) if center is not None else "待定位"
                finding = status
                if solid := row.get("solid_recheck"):
                    if solid["status"] == "positive_volume":
                        finding += f" · 实体复算 {solid['volume_mm3']:.3f} mm³"
                        position = "<br>".join(
                            cell(", ".join(f"{coordinate:.2f}" for coordinate in region["centroid_mm"]))
                            for region in solid["regions"] if region["volume_mm3"] > 0)
                    elif solid["status"] == "no_positive_volume":
                        finding += " · 实体复算未见正体积"
                    else:
                        finding += " · 实体复算待核"
                    if sources := solid.get("occurrences"):
                        detail = "".join(f"<li>{cell(o['file'])} · {cell(o['configuration'])}</li>" for o in sources)
                        labels = cell(labels) + f"<details><summary>零件与构型</summary><ul>{detail}</ul></details>"
                    else:
                        labels = cell(labels)
                else:
                    labels = cell(labels)
                interference_rows.append(f"<tr><td>{name}</td><td>{labels}</td>"
                                         f"<td>{shown}</td><td>{position}</td><td>{cell(finding)}</td></tr>")
        for bom in assembly["boms"]:
            link = check(bom)
            if workbook := bom.get("workbook"):
                source = "原生回读" if bom["source"] == "cad" else "规格推算 · 待复核"
                link = f'<a href="{cell(workbook)}">查看 BOM</a> · {source} · {bom["lines"]} 行'
                if config := bom.get("configuration"):
                    link += f" · {cell(config)}"
                if match := bom.get("drawing_bom_verification"):
                    link += f" · 已核对图纸明细 {len(match['rows'])} 行"
                issues.extend(findings(assembly["name"], bom["findings"]))
            assemblies.append(f"<tr><td>{name}</td><td>{cell(bom.get('drawing') or '')}</td>"
                              f"<td>{link}</td><td>{summary}</td></tr>")

    source_rows = []
    for item in report.get("source_review", {}).get("parts", ()):
        uses = "<br>".join(f"{cell(name)} × {qty}" for name, qty in item["assemblies"].items())
        sheets = "<br>".join(map(cell, item["drawings"]))
        notes = "<br>".join(map(cell, item["notes"]))
        if copies := item.get("alternate_pdf_sha256"):
            hashes = [item["pdf_sha256"], *copies]
            notes += "<br>待核 PDF 指纹（前 12 位） " + "、".join(cell(h[:12]) for h in hashes if h)
        state = "暂停放行" if item["status"] == "hold" else "仅供复核"
        source_rows.append(f"<tr><td>{cell(item['name'])}<br>{cell(item['part_no'])}</td>"
                           f"<td>{state}</td><td>{uses}</td><td>{sheets}</td><td>{notes}</td></tr>")
    gates = "".join(f"<li>{GATES.get(key, cell(key))} · {'通过' if passed else '待处理'}</li>"
                    for key, passed in report["gates"].items())
    edits = []
    for edit in report["edits"]:
        repairs = edit.get("saved_edit_verification", {}).get("ordinate_repairs", ())
        controls = "".join(
            f"<li>{cell(row['sheet'])} · {cell(row['view'])} · {cell(row['name'])} · {cell(row['value_mm'])} mm</li>"
            for row in repairs
        )
        edits.append(f"<li>{cell(edit['description'])}" + (f"<ul>{controls}</ul>" if controls else "") + "</li>")
    references = [f"<tr><td>{cell(saved)}</td><td>{cell(source)}</td></tr>"
                  for saved, source in report.get("reference_map", {}).items()]
    title = f"{cell(report['project'])} 工程图复核"

    def table(rows, headers, empty):
        if not rows:
            return f"<p>{empty}</p>"
        head = "".join(f"<th scope='col'>{header}</th>" for header in headers)
        return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; color: #202934; font: 16px/1.6 system-ui, sans-serif }}
table {{ width: 100%; border-collapse: collapse; overflow-wrap: anywhere }}
th, td {{ border-bottom: 1px solid #d7dfe5; padding: .5rem; text-align: left; vertical-align: top }}
th {{ background: #edf2f6 }}
.sheets {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,28rem),1fr)); gap:1rem }}
.sheets a {{ display:block; color:#14526d; overflow-wrap:anywhere }}
.sheets img {{ display:block; width:100%; max-height:36rem; object-fit:contain; border:1px solid #d7dfe5 }}
</style></head><body><main>
<h1>{title}</h1>
<p>工作区 {cell(report['change_id'])} · CAD 目标 {cell(report['target'])} · <a href="review.json">检查证据</a></p>
{('<h2>出图标准</h2><p>自动核对仅覆盖下列证据。安全评审和生产放行需另行确认。</p>' + table(priorities, ('优先顺序', '本次证据与缺项', '工程复核'), '')) if priorities else ''}
{_preview_gallery(report.get('sheet_previews'))}
<h2>工程图</h2>
{table(drawings, ('图名', '印刷 PDF', '原生检查'), '当前会话没有工程图。')}
{('<h2>钣金展开 DXF</h2>' + table(flat_dxfs, ('零件', '文件', '单位', '图元数', '检查结果'), '')) if flat_dxfs else ''}
{('<h2>选型计算</h2>' + table(calculations, ('计算书', '选型结果', '本版参数', '计算书复算与提示'), '')) if calculations else ''}
{('<h2>交付范围待核</h2>' + table(delivery_rows, ('来源', '实例或图纸', '问题', '要求', '当前值'), '')) if delivery_rows else ''}
{('<h2>缺少工程图的零件</h2>' + table(missing_part_drawings, ('图号', '零件', '模型文件'), '')) if missing_part_drawings else ''}
{('<h2>配套工程图待确认的装配</h2>' + table(missing_assembly_drawings, ('图号', '装配', '模型文件'), '')) if missing_assembly_drawings else ''}
{('<h2>明细表字样待复核</h2>' + table(bom_cell_issues, ('图纸', '页及单元格', '字段', '原生值', '印刷值', '检查结果'), '')) if bom_cell_issues else ''}
{('<h2>技术要求印刷待复核</h2>' + table(technical_notes, ('图纸', '注释位置', '原生文字', '印刷文字', '检查结果'), '')) if technical_notes else ''}
{('<h2>孔说明印刷待复核</h2>' + table(hole_notes, ('图纸', '注释位置', '原生文字', '印刷文字', '检查结果'), '')) if hole_notes else ''}
{('<h2>槽底粗糙度印刷待复核</h2>' + table(floor_finish_print, ('图纸', '标注位置', '原生 Ra（μm）', '印刷字样', '检查结果'), '')) if floor_finish_print else ''}
{('<h2>序号图框待复核</h2>' + table(balloon_issues, ('图纸', '图页及视图', '序号及标注名', '页坐标（mm）', '检查结果'), '')) if balloon_issues else ''}
{('<h2>相邻序号重叠</h2>' + table(balloon_overlaps, ('图纸', 'PDF 页', '序号、图页、视图及标注名', '重叠量（mm）'), '')) if balloon_overlaps else ''}
{('<h2>序号引线待复核</h2>' + table(leader_issues, ('图纸', 'PDF 页', '序号、图页、视图及标注名', '疑似冲突'), '')) if leader_issues else ''}
{('<h2>序号试排建议（未改图）</h2><p>保留原引线端点，同页建议须一起预检。请在副本上移动，重开后检查附着和明细，并复印 PDF 核对图框、文字与引线。</p>' + table(leader_moves, ('图纸', '图页及视图', '序号及标注名', '新标注位置 X，Y（mm，图纸左下角起）'), '')) if leader_moves else ''}
{('<h2>序号字样待复核</h2>' + table(balloon_labels, ('图纸', '图页及视图', '原生序号及标注名', '印刷字样', '检查结果'), '')) if balloon_labels else ''}
{('<h2>原生孔径与极限偏差</h2>' + table(hole_diameters, ('图名', '视图', '孔组', '孔径（mm）', '上偏差（mm）', '下偏差（mm）'), '')) if hole_diameters else ''}
{('<h2>剖视槽底厚度</h2>' + table(section_floors, ('图名', '视图', '标注', '关联边 Z（mm）', '厚度（mm）', '上下偏差（mm）'), '')) if section_floors else ''}
{('<h2>单端开口槽宽度</h2>' + table(groove_widths, ('图名', '视图', '标注', '关联槽壁（mm）', '宽度（mm）', '上下偏差（mm）'), '')) if groove_widths else ''}
{('<h2>关联距离与对称公差</h2>' + table(edge_distances, ('图名', '视图', '标注', '模型投影取点（mm）', '测量轴和距离（mm）', '上下偏差（mm）'), '')) if edge_distances else ''}
{('<h2>槽底粗糙度</h2>' + table(floor_finishes, ('图名', '视图', '标注', 'Ra（μm）', '槽底 Z（mm）', '引线尖端页坐标（mm）'), '')) if floor_finishes else ''}
{('<h2>原生孔标注定位</h2>' + table(hole_callouts, ('图名', '图页及视图', '标注', '页坐标（mm）'), '')) if hole_callouts else ''}
{_comparison_html(report['comparison'], table) if 'comparison' in report else ''}
{_purchase_review_html(report['drawings'], table)}
{_production_review_html([*report['drawings'], *report.get('assemblies', ())], table)}
{f"<h2>历史生产资料</h2><p>学习记录读取待核 · {cell(report['purchase_review_error'])}</p>" if 'purchase_review_error' in report else ''}
{('<h2>装配检查</h2>' + table(assemblies, ('装配', '对应图纸', '明细表', '干涉检查'), '')) if assemblies else ''}
{_imported_sources_html(report.get('assemblies', []), table)}
{table(interference_rows, ('装配', '组件', '体积（mm³）', '干涉形心 XYZ（mm）', '结果'), '') if interference_rows else ''}
{_parts_only_html(report.get('assemblies', []), table)}
<h2>会话检查</h2><ul>{gates}</ul>
{('<h2>待复核零件 · 禁止投产</h2>' + table(source_rows, ('零件及图号', '状态', '各级用量（勿累加）', '关联图纸', '待核说明'), '')) if source_rows else ''}
{('<h2>独立安装位清单</h2>' + table(coverage_rows, ('装配', '依据及版次', '匹配数', '核对结果'), '')) if coverage_rows else ''}
{('<h2>导入时重绑的路径</h2>' + table(references, ('旧图保存路径', '导入的模型源路径'), '')) if references else ''}
{f'<h2>修改记录</h2><ul>{"".join(edits)}</ul>' if edits else ''}
{_edit_outcomes_html(report['edits'], table)}
<h2>规则发现</h2>
{table(issues, ('对象', '规则', '等级', '问题', '处理建议'), '会话规则未报告问题。')}
{('<h2>悬空标注</h2>' + table(annotations, ('图名', '图页', '视图', '标注', '位置（mm）', '可见位置'), '')) if annotations else ''}
</main></body></html>
"""
