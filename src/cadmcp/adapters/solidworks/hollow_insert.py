"""Free-state hollow insert, separate from the host part and its drawing."""
import hashlib
import json
import math

from ...insert_design import InsertDesign
from ...learn.port_body import _residual, axial_section
from ...learn.step_pair import _volume
from ...port_sheet import turned_preview
from ..native import NativeOp
from .port_body import _revolve, replay_port_geometry


def compile_insert(land, profiles, shape, *, stack_review=None, pilot_selection=None):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    identity = dict(part=land.part, outer=profiles["outer"], bore=profiles["bore"])
    design = isinstance(land, InsertDesign)
    if design:
        identity["design"] = land.model_dump(mode="json")
    if pilot_selection:
        identity["pilot_selection"] = pilot_selection
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    props = dict(Designer="AI", DesignedBy="AI", DrawnBy="AI", CADMCP_REVIEW="hold",
                 CADMCP_SCOPE="free_state_insert", CADMCP_SPEC_SHA256=digest)
    ops = [NativeOp("new_document", dict(kind="part", template="")),
           NativeOp("set_units", dict(system="MMGS")),
           NativeOp("set_custom_properties", dict(properties=props))]
    for key, cut in (("outer", False), ("bore", True)):
        _revolve(ops, "Insert_"+key, [0, 0, 0], [1, 0, 0], profiles[key], cut=cut)
    trial = replay_port_geometry(ops)
    mass = GProp_GProps()
    BRepGProp.VolumeProperties_s(trial, mass, True)
    if (_residual(trial, shape) or _residual(shape, trial)
            or not math.isclose(_volume(trial), profiles["volume_mm3"], rel_tol=1e-7)
            or math.dist(mass.CentreOfMass().Coord(), profiles["center_mm"]) > 1e-6):
        raise ValueError("insert_replay_mismatch")
    ops.extend([NativeOp("rebuild", dict(force=True)), NativeOp("collect_feature_errors"),
                NativeOp("verify_port_body", dict(volume_mm3=profiles["volume_mm3"], center_mm=profiles["center_mm"])),
                NativeOp("save_as", dict(name="InsertReview_"+digest[:16], ext=".SLDPRT"))])
    axial = axial_section(trial)
    drawing = _drawing(land.part, profiles, trial, axial, props, ops[-1].args["name"],
                       bore_pm=land.bore_pm_mm if design else None,
                       chamfer=(land.end_chamfer or land.locator_chamfer) if design else None,
                       pilot_selection=pilot_selection,
                       shoulder=land.seat.shoulder if design and land.seat else None,
                       stack=land.axial_stack if design else None, stack_review=stack_review)
    return dict(status="offline_replayed", executed=False, production_release=False, spec_sha256=digest,
                drawing=drawing,
                operations=[op.to_dict() for op in ops], profiles=profiles,
                preview_svg=turned_preview(axial, {"flats": [], "bores": [profiles["bore"]]},
                                           digest, "reconstruction"))


def _drawing(part, profiles, trial, axial, props, name, *, bore_pm=None, chamfer=None, stack=None, stack_review=None,
             shoulder=None, pilot_selection=None):
    from ...insert_drawing import insert_layout, insert_preview
    from ...learn.turned_step import transverse_section
    from .turned_drawing import review_ops

    result = dict(status="withheld", executed=False, production_release=False, operations=[])
    try:
        cross = transverse_section(trial, dict(outer=profiles["outer"], flats=[], bores=[(0, 0, profiles["bore"])]))
        length_pm = None
        if stack:
            if not stack_review or stack_review["selected_index"] is None:
                raise ValueError("missing_stack_review")
            index = stack_review["selected_index"]
            row = stack_review["choices"][index]
            length_pm = stack.deviation(index)
            if row["length_pm_mm"] != length_pm or row["length_mm"] != stack.lengths()[index] or row["issues"]:
                raise ValueError("stack_offer_mismatch")
        layout = insert_layout(profiles, axial, cross, bore_pm=bore_pm, length_pm=length_pm)
        if stack:
            if stack.offers:
                layout["margin_note"] = (f"总高余量 {row['height_margin_mm']:g} mm　"
                                         f"要求 ≥ {stack.required_height_margin_mm:g} mm")
            if not math.isclose(row["length_mm"], layout["dimensions"][0]["value"], abs_tol=1e-8):
                raise ValueError("stack_length_mismatch")
            lo, hi = row["height_interval_mm"]
            layout["stack_note"] = (f"总长公差为试算值　装配总高 {lo:g}～{hi:g} mm　"
                                    f"最短直段 {row['min_straight_mm']:g} mm")
        if pilot_selection and layout["locator"]["neck_mm"] != pilot_selection["selected_mm"]:
            raise ValueError("pilot_selection_mismatch")
        if chamfer:
            layout["edge_limit_note"] = f"每处最大退让试算值 {chamfer.maximum_mm:g} mm"
        preview = insert_preview(part, layout, profiles, axial, cross)
    except (ValueError, RuntimeError) as exc:
        return dict(**result, reasons=[str(exc)])
    fields = dict(props, Description=part, Scale=f"{layout['scale']:g}:1")
    notes = ["自由态中空件　禁止投产", "设计 AI　制图 AI　单位 mm",
             "材料、硬度、公差及受压状态待核"]
    if "locator" in layout:
        fields.update(PartNo=part, Description="带法兰定位套")
        notes[0] = "定位套试算　禁止投产"
        notes[2] = "材料、配合、肩面公差及承载能力待核"
    if spacer := layout.get("spacer") or layout.get("locator"):
        notes.extend([spacer["note"], layout["edge_limit_note"]])
    if shoulder:
        notes.append(f"肩根按 R{shoulder.root_radius_max_mm:g} 上限试算　模型保留直角")
        notes.append(f"配套座孔入口最小倒角 {shoulder.entry_chamfer_min_mm:g} × 45°　待核")
    if pilot_selection:
        criteria = pilot_selection["request"]
        notes.append(f"试算预留　游隙 {criteria['play_reserve_mm']:g} mm　单边间隙 {criteria['gap_reserve_mm']:g} mm")
    if stack:
        notes.append(layout["stack_note"])
        if margin := layout.get("margin_note"):
            notes.append(margin)
    if bore_pm is not None:
        notes.append("直孔偏差为设计试算值，尚未批准" if bore_pm else "直孔按名义尺寸试算，公差待定")
    ops = review_ops(name, fields, layout, notes)
    result.update(status="offline_planned", model=name+".SLDPRT", section_layout=layout,
                  preview_svg=preview, operations=[op.to_dict() for op in ops],
                  requires="same_executor_after_insert_save")
    return result
