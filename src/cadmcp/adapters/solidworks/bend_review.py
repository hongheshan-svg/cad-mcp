"""Replay the native feature and bind its two principal views to the same saved arc."""
import base64
import hashlib
import json
import math
from pathlib import Path

from ...bend_guide import _section
from ...ir.resolve import resolve_part
from ...learn.sector_check import check_sector
from ...learn.step_change import _difference
from ...learn.step_leaf import _measure
from ..native import NativeOp
from .bend_arc import bend_arc_ops, replay_bend_arc


def _layout(bounds):
    low, high = bounds
    x, y, z = [b-a for a, b in zip(low, high, strict=True)]
    # First angle: the +X view is left of the +Z view. Leave the right
    # column for the process notes and the lower strip for the GB frame.
    for scale in (2., 1., .5, .4, .2, .1, .05):
        if (x+z)*scale <= 150 and y*scale <= 145 and min(x, y, z)*scale >= 4:
            break
    else:
        raise ValueError("bend_views_outside_readable_A3_range")
    cy = 167.
    side = 43+z*scale/2
    front = 78+(z+x/2)*scale
    centers = dict(right=[side, cy], front=[front, cy])
    top = cy+y*scale/2+14
    targets = [dict(view=view, axis=axis, value=value, ref="overall_"+axis, pos=pos,
                    orient=orient, part_extent=True, required=True, verify_nominal=True)
               for view, axis, value, pos, orient in [
                   ("right", "z", z, [side, top], "h"),
                   ("right", "y", y, [29., cy], "v"),
                   ("front", "x", x, [front, top], "h")]]
    return dict(centers=centers, scale=scale, targets=targets)


def _drawing(q, profile, name, props, layout):
    scale = layout["scale"]
    model = name+".SLDPRT"
    fields = dict(props, DrawnBy="AI", Weight="待核",
                  Scale=f"{scale:g}:1" if scale >= 1 else f"1:{1/scale:g}")
    notes = ["技术要求", "待复核　禁止投产", "设计 AI　单位 mm",
             f"轨道中心 R{q.radius_mm:g}　圆心角 {q.angle_deg:g}°",
             f"径内肩 {profile.inner_mm:g}　径外肩 {profile.outer_mm:g}",
             f"单侧边界误差 ±{q.edge_error_mm:g}",
             f"上口半宽 {q.side_mm:g}　全宽 {q.width_mm:g}",
             f"槽深 {q.depth_mm:g} ±{q.depth_error_mm:g}",
             f"肩下厚 {q.thickness_mm:g}　挡边高 {q.wall_height_mm:g}",
             "接缝、定位、安装孔与磨损待核"]
    proof = dict(model=model, **layout, expected_notes=notes)
    ops = [NativeOp("new_drawing", dict(sheet="A3", template="", width=420, height=297,
                                        projection="first_angle", scale=scale, review_weight=True)),
           NativeOp("set_custom_properties", dict(properties=fields))]
    for view, center in layout["centers"].items():
        ops.append(NativeOp("model_view", dict(view=view, sw_view="*"+view.title(), model=model,
                            center=center, scale=scale, rotate_deg=0, display="hidden_removed",
                            from_saved_part=True)))
    ops.append(NativeOp("verify_turned_views", dict(model=model, scale=scale, centers=layout["centers"])))
    ops.extend(NativeOp("overall_dimension", row) for row in layout["targets"])
    ops.extend([NativeOp("note", dict(text="\n".join(notes), at=[253, 257], anchor="above_title_block")),
                NativeOp("rebuild", dict(force=True)),
                NativeOp("fit_gb_signatures"),
                NativeOp("record_title_metadata", dict(expected={"DrawnBy": "AI", "DesignedBy": "AI"})),
                NativeOp("verify_bend_review", proof),
                NativeOp("save_as", dict(name=name+"_Review", ext=".SLDDRW")),
                NativeOp("export", dict(format="pdf", required=True, reopen_saved=True,
                                        expected_notes=notes, expected_bend=proof))])
    return dict(status="offline_planned", model=model, operations=[o.to_dict() for o in ops],
                production_release=False, executed=False, scope="projected_extents_and_notes", layout=layout)


def prepare_bend_review(q, report):
    """Only called on a fresh trial, never accept serialized operations from a client."""
    result = dict(status="withheld", executed=False, production_release=False, operations=[])
    if "trial" not in report or report.get("reason"):
        return dict(result, reasons=[report.get("reason", "missing_trial")])
    try:
        index = report["trial_index"]
        trial = report["trial"]
        if (report["product_sha256"] != q.product.sha256 or report["trials"][index]["issues"]
                or not trial["rules"]["passed"]):
            raise ValueError("trial_binding_mismatch")
        profile = q.profiles[index]
        outline = resolve_part(_section(q, profile)).profile.outline
        arc = trial["arc"]
        data = base64.b64decode(arc["step_base64"], validate=True)
        if hashlib.sha256(data).hexdigest() != arc["sha256"] or not arc["readback"]:
            raise ValueError("arc_step_changed")
        solids = []
        _measure(1, data, _capture=solids)
        source, = solids
        features = bend_arc_ops(outline, q.radius_mm, q.angle_deg)
        replay = replay_bend_arc(features)
        for key, shape in (("source", source), ("replay", replay)):
            proof = check_sector(shape, outline, q.radius_mm, q.angle_deg)
            result[key] = proof
            if not proof["passed"]:
                raise ValueError(key+"_sector_check")
        result["difference"] = _difference(source, replay)
        if not result["difference"]["same_solid"]:
            raise ValueError("arc_step_mismatch")
        expected = proof["expected"]
        layout = _layout(expected["bounds_mm"])
        # STEP export headers can change on each run. Bind the name to the
        # design and the selected profile, retain the actual export hash separately.
        payload = q.model_dump(mode="json")
        payload["product"] = q.product.model_dump(exclude={"step", "native"})
        payload["selected_profile"] = index
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        name = "BendReview_"+digest[:24]
        props = dict(Designer="AI", DesignedBy="AI", CADMCP_REVIEW="hold", CADMCP_SPEC_SHA256=digest,
                     CADMCP_SOURCE_SHA256=q.product.sha256, CADMCP_ARC_SHA256=arc["sha256"],
                     PartNo=q.part_no+"-ARC", Description="偏心槽圆弧导轨", Revision=q.revision, Material=q.material)
        ops = [NativeOp("new_document", dict(kind="part", template="")),
               NativeOp("set_units", dict(system="MMGS")),
               NativeOp("set_custom_properties", dict(properties=props)), *features,
               NativeOp("rebuild", dict(force=True)), NativeOp("collect_feature_errors"),
               NativeOp("verify_port_body", dict(volume_mm3=expected["volume_mm3"], center_mm=expected["centroid_mm"])),
               NativeOp("save_as", dict(name=name, ext=".SLDPRT"))]
        result.update(status="offline_replayed", operations=[op.to_dict() for op in ops],
                      drawing=_drawing(q, profile, name, props, layout), arc_sha256=arc["sha256"], spec_sha256=digest)
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        result["reasons"] = [str(exc)]
    return result


def verify_bend_review(ex, model, centers, scale, targets, expected_notes):
    """Read live views both before save and after reopen, without stale COM handles."""
    from ...pdf_delivery import match_native_notes
    from .executor import MM, SW_ZH_CN_VIEWS, OpFailed, drawing_dimension_id, sheet_projection

    match_native_notes(expected_notes, ex.drawing_technical_notes())
    if sheet_projection(ex.model.GetCurrentSheet().GetProperties2()) != "first_angle":
        raise OpFailed("bend projection changed")
    bindings = ex.readback.get("overall_dimension_bindings", {})
    seen = {}
    view = ex.model.GetFirstView().GetNextView()
    while view is not None:
        orientation = view.GetOrientationName()
        role = next((k for k in centers if orientation in ("*"+k.title(), SW_ZH_CN_VIEWS.get("*"+k.title(), ""))), None)
        if (not role or role in seen or not orientation or view.ReferencedDocument is None
                or Path(view.ReferencedDocument.GetPathName()).resolve() != (ex.out_dir/model).resolve()
                or not math.isclose(view.ScaleDecimal, scale, abs_tol=1e-6)
                or not math.isclose(math.remainder(view.Angle, math.tau), 0., abs_tol=1e-6)):
            raise OpFailed("unexpected bend view orientation, scale or source")
        x, y, u, v = (float(t)/MM for t in view.GetOutline())
        if (not (15 <= x < u <= 245 and 55 <= y < v <= 283)
                or math.dist([(x+u)/2, (y+v)/2], centers[role]) > .35):
            raise OpFailed("bend view left its planned area")
        seen[role] = [x, y, u, v]
        rows = ex._native_view_dimensions(view)
        for target in targets:
            if target["view"] != role:
                continue
            identity = bindings.get(target["ref"], {})
            matches = [r for r in rows if r["kind"] == "linear" and r["associative"] and r["nominal"]
                       and math.isclose(r["value_mm"], target["value"], abs_tol=.001)
                       and identity.get("id") and drawing_dimension_id(r["name"]) == identity["id"]
                       and identity.get("view") == view.Name and identity.get("role") == role]
            if len(matches) != 1:
                raise OpFailed("missing or changed bend extent "+target["ref"])
            rows.remove(matches[0])
        if rows:
            raise OpFailed("extra bend dimensions")
        view = view.GetNextView()
    if seen.keys() != centers.keys() or seen["right"][2] >= seen["front"][0]:
        raise OpFailed("incomplete or overlapping bend views")
    return dict(outlines=seen, verified=len(targets))
