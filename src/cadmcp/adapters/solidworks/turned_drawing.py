"""Compile a separate, unexecuted SW review drawing stage for a replayed part."""
from ...axial_callouts import symbol_notes
from ..native import NativeOp
from .compile import SW_VIEW


def compile_turned_review(plan, sheet, info, evidence):
    result = dict(status="withheld", operations=[], executed=False, production_release=False)
    if sheet["status"] != "review_only" or not sheet.get("section_layout"):
        return dict(**result, reasons=[sheet.get("layout_issue", "review_withheld")])
    props = plan["operations"][2]["args"]["properties"]
    last = plan["operations"][-1]
    if (plan["status"] != "offline_replayed" or last["op"] != "save_as" or last["args"]["ext"] != ".SLDPRT"
            or props["CADMCP_SPEC_SHA256"] != sheet["spec_sha256"]
            or props["CADMCP_SOURCE_SHA256"] != sheet["source_sha256"]):
        return dict(**result, reasons=["part_binding_mismatch"])
    layout = sheet["section_layout"]
    scale = layout["scale"]
    name = last["args"]["name"]
    model = name+".SLDPRT"
    fields = dict(props, PartNo=info.part_no, Description=info.title, DesignedBy="AI", DrawnBy="AI",
                  Scale=f"{scale:g}:1" if scale >= 1 else f"1:{1/scale:g}")
    notes = ["待复核　禁止投产", "设计 AI　单位 mm", "仅核名义几何及所列尺寸"]
    if locator := sheet.get("locator"):
        notes.extend([locator["note"], "定位配合、肩面及端面公差待核"])
    if spacer := sheet.get("spacer"):
        notes.append(spacer["note"])
        notes.append("端面平环及倒角公差待核")
    if evidence:
        fields.update(Material=evidence.material, Revision=evidence.revision,
                      CADMCP_PDF_SHA256=evidence.expected_sha256)
        notes.append(f"采购图 {evidence.revision}　{evidence.material}")
        if thread := evidence.external_thread:
            notes.append(f"M{thread.diameter_mm:g}×{thread.pitch_mm:g}　配合及有效牙长待核")
        neighbor = (sheet.get("mating_fit") or {}).get("insertion", {}).get("neighbor", {})
        if neighbor.get("thread_companion"):
            notes.append("配作图号、版次须复核")
        if retention := neighbor.get("axial_retention"):
            fields["CADMCP_RETENTION"] = "hold"
            if retention["before_approach"]["status"] == "open_exit":
                notes.append("预装件可轴向退出，临时保持待核")
    if review := sheet.get("revision_review"):
        fields["CADMCP_SUBSTITUTION"] = "hold"
        fields["CADMCP_PREVIOUS_STEP_SHA256"] = review["previous"]["step_sha256"]
        notes.append(f"旧版 {review['previous']['part_no']}　总长变化 {review['length_change_mm']:+g} mm")
        notes.append("换版待核，禁止直接代用")
        if trials := review.get("axial_trials"):
            for flag, label in (("outside_zone_risk", "邻件区外干涉"), ("fixed_insert_od_risk", "固定嵌件包络重叠")):
                hits = [s["depth_mm"] for s in trials["current"]["samples"] if s[flag]]
                if hits:
                    notes.append(f"本版抽测深度 {min(hits):g} mm　{label}")
            if trials.get("hollow_insert_checked"):
                hits = [s["depth_mm"] for s in trials["current"]["samples"] if s["fixed_hollow_risk"]]
                if hits:
                    notes.append(f"本版抽测深度 {min(hits):g} mm　中空件实体重叠")
            notes.append("固定转角抽测，未核压缩及螺旋运动")
    comparisons = sheet.get("axial_comparisons", [])
    notes.extend(symbol_notes(comparisons))
    conflicts = [r for r in comparisons if r["status"] in ("review_required", "binding_rejected")]
    if conflicts:
        fields["CADMCP_AXIAL_REVIEW"] = "hold"
        captions = dict(overall="总长", flat_length="铣平长", flat_from_low="铣平低端余量",
                        flat_from_high="铣平高端余量", step_from_low="低 X 端孔深", step_from_high="高 X 端孔深")
        for r in conflicts:
            if r["status"] == "binding_rejected":
                continue
            notes.append(f"{captions[r['feature']]}试读　图 {r['pdf_mm']:g} / STEP {r['step_mm']:g}　待核")
    ops = review_ops(name, fields, layout, notes)
    result.update(status="offline_planned", model=model, operations=[op.to_dict() for op in ops],
                  axial_conflicts=conflicts,
                  thread_symbol_traces=[r for r in comparisons if "symbol_trace" in r],
                  scope="single_sheet_geometry_review", requires="same_executor_after_part_save")
    return result


def review_ops(name, fields, layout, notes):
    scale = layout["scale"]
    model = name+".SLDPRT"
    notes = ["技术要求", *notes]
    ops = [NativeOp("new_drawing", dict(sheet="A3", template="", width=420, height=297,
                                        projection="first_angle", scale=scale, review_weight=True)),
           NativeOp("set_custom_properties", dict(properties=dict(fields, Weight="待核"))),
           NativeOp("model_view", dict(view="top", sw_view=SW_VIEW["top"][0], model=model,
                                       center=layout["top"], scale=scale, rotate_deg=0,
                                       display="hidden_removed", from_saved_part=True))]
    for view, label, kind in (("front", "B", "longitudinal"), ("right", "A", "transverse")):
        ops.append(NativeOp("section_cut", dict(view=view, parent="top", label=label, kind=kind,
                                                 points=layout[kind], center=layout[view], required=True)))
    ops.append(NativeOp("verify_turned_views", dict(model=model, scale=scale,
                        centers={key: layout[key] for key in ("top", "front", "right")})))
    for target in layout["dimensions"]:
        ops.append(NativeOp("overall_dimension", dict(view="front", verify_nominal=True,
                                                       required=True, **target)))
    ops.extend([NativeOp("note", dict(text="\n".join(notes), at=[253, 257], anchor="above_title_block")),
                NativeOp("rebuild", dict(force=True)),
                NativeOp("fit_gb_signatures"),
                NativeOp("record_title_metadata", dict(expected={"DrawnBy": "AI", "DesignedBy": "AI"})),
                NativeOp("verify_turned_dimensions", dict(targets=layout["dimensions"], expected_notes=notes)),
                NativeOp("save_as", dict(name=name+"_Review", ext=".SLDDRW")),
                NativeOp("export", dict(format="pdf", required=True, reopen_saved=True, expected_notes=notes))])
    return ops
