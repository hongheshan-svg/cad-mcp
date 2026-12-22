"""Generate a virtual annulus for review, without proposing hardware or an insertion path."""
from ..detailing import check_drawing, plan_part_drawing
from ..errors import CadError
from ..ir import DrawingSpec, PartSpec
from ..ir.assembly_resolve import invert_rigid, matmul, translate
from ..ir.resolve import resolve_part
from ..rules import check_part, summarize
from .step_pair import _bounds, _mounted, _read
from .step_sections import _compare_solid


def _solid(t, diameter):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .step_access import _cylinder

    def rod(d, pad):
        return _cylinder([0., 0., 0.], [0., 0., 1.], d/2, -pad, t.length_mm+pad)

    cut = BRepAlgoAPI_Cut(rod(diameter, 0), rod(t.bore_mm, 1.))
    if not cut.IsDone() or cut.Shape().IsNull():
        raise ValueError("invalid annular volume")
    return cut.Shape()


def _plan(t, diameter):
    part = PartSpec(name="SpaceRing", part_no=t.part_no, title="回转空间校核环",
                    material=t.material, surface_treatment="虚拟占位",
                    parameters=dict(Length=t.length_mm, Outer=diameter, Bore=t.bore_mm),
                    base=dict(type="shaft", steps=[dict(length="Length", diameter="Outer")],
                              bores=[dict(diameter="Bore")]))
    # Two vertical diameter labels share the axial span in a full section.
    scale = next((s for s in (10, 5, 2) if t.length_mm*s <= 160 and diameter*s <= 150), "auto")
    sheet = DrawingSpec(model=part.name, sheet="A3", scale=scale, part_left_reserve_mm=25,
                        title_block=dict(designer="AI", revision="T1", Quantity="1"),
                        notes=["仅供数字装配空间复核，禁止加工或装机。",
                               "同轴放置，轴向居中于待查实体。",
                               "材料仅为建模占位，未核定公差或强度。",
                               "未验证装入路径、工具操作及锁紧。"]).for_ai()
    resolved = resolve_part(part)
    findings = check_part(resolved)
    plan = plan_part_drawing(sheet, resolved, frame_left_mm=25)
    findings.extend(check_drawing(plan))
    # This recipe uses two parallel, vertical, linked diameter dimensions.
    # Reserve 5 mm on paper for the rotated text and line separation.
    lines = [d.extra["sheet_pos"][0] for d in plan.dims
             if d.ref in ("bore0_dia", "step0_dia") and (d.extra or {}).get("sheet_pos")]
    view = plan.views[0]
    if len(lines) != 2 or min(abs(lines[1]-lines[0]),
                              min(lines)-view.origin_on_sheet[0]+view.size_mm[0]/2) < 5:
        raise ValueError("insufficient space for the two printed ring diameters")
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(findings)


def screen_ring(q, frame, local, radius, offsets, trials, obstacles, missing, outside, load, sample):
    t = q.ring
    lo, hi = _bounds(local)
    if (t.offset_mm not in offsets or t.length_mm > hi[2]-lo[2]
            or len(set(t.outside_mm)) != len(t.outside_mm) or min(t.outside_mm) <= t.bore_mm):
        raise ValueError("check ring offset, axial span and distinct outside diameters")
    if t.bore_mm/2-radius < t.reserve_mm:
        raise ValueError("insufficient bore for full rotation and requested radial reserve")
    # The ring is contained within the screened axial interval. Expanding the
    # cylinder radially by dr can decrease its distance to a box by at most dr.
    if outside is not None and outside-(max(t.outside_mm)/2-radius) <= t.reserve_mm:
        raise ValueError("increase screen distance to include all possible ring neighbors")
    center = (lo[2]+hi[2])/2+t.offset_mm
    matrix = matmul(invert_rigid(frame), translate(0, 0, center-t.length_mm/2))
    alternatives = []
    result = dict(scope="virtual_volume_at_one_pose", transform_mm=matrix, offset_mm=t.offset_mm,
                  length_mm=t.length_mm, bore_mm=t.bore_mm, reserve_mm=t.reserve_mm,
                  alternatives=alternatives, issues=[], trial=None, production_release=False,
                  access_verified=False, purchase_authorized=False)
    if missing:
        result["issues"].append("missing_exports")
        return result
    selected = None
    for diameter in t.outside_mm:
        raw = _solid(t, diameter)
        placed = _mounted(raw, matrix[:3])
        hits = [sample(placed, obj) for obj in [trials[offsets.index(t.offset_mm)], *obstacles]]
        fits = all(h["status"] == "separated" and h["distance_mm"] >= t.reserve_mm for h in hits)
        alternatives.append(dict(outer_mm=diameter, meets_static_reserve=fits,
                                 moving=hits[0], neighbors=hits[1:]))
        if fits:
            try:
                trial, rules = _plan(t, diameter)
            except (CadError, ValueError) as exc:
                alternatives[-1]["plan_error"] = str(exc)
                continue
            alternatives[-1]["rules"] = rules
            if selected is None and rules["passed"] and not rules["warnings"]:
                selected = diameter, raw, trial, rules
    if selected is None:
        result["issues"].append("drawing_or_part_rules" if any(a["meets_static_reserve"] for a in alternatives)
                                else "no_static_candidate")
        return result
    diameter, raw, trial, rules = selected
    result["selected_outer_mm"] = diameter
    if t.readback:
        check = result["readback"] = _compare_solid(_read(load(t.readback)), raw)
        if not check["matched"]:
            result["issues"].append("readback_mismatch")
            return result
    result["rules"] = rules
    result["trial"] = trial
    return result
