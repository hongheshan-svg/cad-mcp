"""Compare straight through slots on two single solids in a declared common frame."""
import math

from .locator_walls import _items, _profile, _TOL
from .pad_support import _area, _boolean
from .port_body import _residual
from .step_pair import _read, _volume


def _pair(first, second, direction):
    if abs(first["width_mm"]-second["width_mm"]) > _TOL:
        return False
    shifted = [[x+d for x, d in zip(point, direction)] for point in first["end_centers_mm"]]
    ends = second["end_centers_mm"]
    return any(all(math.dist(a, b) <= _TOL for a, b in zip(shifted, order)) for order in (ends, ends[::-1]))


def _web(face, outer, wire):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.TopAbs import TopAbs_WIRE

    gaps = {"outer": None, "other_opening": None}
    for other in _items(face, TopAbs_WIRE, "Wire"):
        if wire.IsSame(other):
            continue
        kind = "outer" if other.IsSame(outer) else "other_opening"
        distance = BRepExtrema_DistShapeShape(wire, other)
        if not distance.IsDone():
            raise ValueError("unresolved slot mouth distance")
        gap = distance.Value()
        if gaps[kind] is None or gap < gaps[kind]:
            gaps[kind] = gap
    return gaps


def _slots(solid, *, measure_web=False, kind="slot"):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_WIRE, TopAbs_SHELL
    from OCP.gp import gp_Vec

    shell, = _items(solid, TopAbs_SHELL, "Shell")
    mouths = []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        outer = BRepTools.OuterWire_s(face)
        for wire in _items(face, TopAbs_WIRE, "Wire"):
            if wire.IsSame(outer):
                continue
            profile = _profile(wire)
            if profile and profile["kind"] == kind:
                if measure_web:
                    profile["web_mm"] = _web(face, outer, wire)
                mouths.append((profile, wire, surface.Plane().Axis().Direction().Coord()))
    if len(mouths) > 256:
        raise ValueError("too many opening profiles")
    slots = []
    while mouths:
        a, wire, normal = mouths.pop()
        matches = []
        for i, (b, _, axis) in enumerate(mouths):
            delta = [y-x for x, y in zip(a["center_mm"], b["center_mm"])]
            depth = math.hypot(*delta)
            if depth <= _TOL or not _pair(a, b, delta):
                continue
            if any(min(math.dist(delta, [sign*depth*v for v in n]) for sign in (-1, 1)) > _TOL
                   for n in (normal, axis)):
                continue
            matches.append((i, delta, depth))
        if len(matches) != 1:
            if kind == "round":
                # Unrelated blind holes are common. Never offer an ambiguous pair.
                continue
            raise ValueError("missing or ambiguous opposed slot opening")
        i, delta, depth = matches[0]
        b, _, _ = mouths.pop(i)
        vector = gp_Vec(*delta)
        walls = BRepPrimAPI_MakePrism(wire, vector).Shape()
        covered = _area(_boolean(BRepAlgoAPI_Common(shell, walls)))
        if not math.isclose(_area(walls), covered, rel_tol=1e-7, abs_tol=1e-5):
            if kind == "round":
                continue
            raise ValueError("incomplete straight slot wall")
        tool = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(wire).Face(), vector).Shape()
        span = 0. if kind == "round" else math.dist(*a["end_centers_mm"])
        width = a["width_mm"]
        expected = (width*span+math.pi*(width/2)**2)*depth
        if not math.isclose(_volume(tool), expected, abs_tol=1e-6, rel_tol=1e-8):
            raise ValueError("invalid slot extrusion")
        row = dict(width_mm=width, length_mm=width+span, depth_mm=depth, volume_mm3=expected,
                   center_mm=[(x+y)/2 for x, y in zip(a["center_mm"], b["center_mm"])],
                   openings=[a, b])
        slots.append((row, tool))
    return slots


def _retained_bores(solid, slots, mount):
    """Only accept clear, straight bores across the same plate faces as a slot."""
    if not any(r.plate_opening == "round" for r in mount.rims) or not slots:
        return []
    from .step_pair import _common

    def across(bore, slot):
        a, b = (x["center_mm"] for x in slot["openings"])
        normal = [(y-x)/slot["depth_mm"] for x, y in zip(a, b)]
        levels = sorted(sum((v-x)*n for x, v, n in zip(a, opening["center_mm"], normal))
                        for opening in bore["openings"])
        return abs(levels[0]) <= _TOL and abs(levels[1]-slot["depth_mm"]) <= _TOL

    return [row for row, tool in _slots(solid, kind="round")
            if any(across(row, slot) for slot in slots) and _common(solid, tool) <= 1e-7]


def _unmatched(left, right):
    unmatched = []
    used = set()
    for row, tool in left:
        matches = [i for i, (other, _) in enumerate(right)
                   if any(all(_pair(a, b, (0, 0, 0)) for a, b in zip(row["openings"], order))
                          for order in (other["openings"], other["openings"][::-1]))]
        if not matches:
            unmatched.append((row, tool))
        elif len(matches) != 1 or matches[0] in used:
            raise ValueError("ambiguous slot identity")
        else:
            used.add(matches[0])
    return unmatched


def _trial(solid, slots, mount, check):
    """Extend the matched cuts together in memory. Retain original review flags."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
    from OCP.gp import gp_Trsf, gp_Vec
    from .step_pair import _require_solid
    from ..slot_mount import screen_mount

    req = mount.limits.web_trial
    bounded = check["bounded"]
    result = dict(scope="planar_mouth_boundaries_only", production_release=False, changes=[], issues=[])
    if not bounded or set(bounded["issues"]) - {"required_travel"}:
        return dict(result, issues=["resolve_fit_first"])
    shape = solid
    expected = 0.
    for axis, limit in zip(check["axes"], bounded["axes"], strict=True):
        if axis["plate_opening"] == "round":
            continue
        index = axis["candidates"][0]["slot_index"]
        slot, tool = slots[index]
        ends = slot["openings"][0]["end_centers_mm"]
        pitch = math.dist(*ends)
        step = req.pitch_step_mm
        extra = math.ceil(limit["symmetric_pitch_increase_mm"] / step) * step
        result["changes"].append(dict(name=axis["name"], original_index=index, pitch_increase_mm=extra))
        if not extra:
            continue
        if extra / 2 >= pitch:
            return dict(result, issues=["extension_outside_overlap_range"])
        expected += slot["width_mm"] * slot["depth_mm"] * extra
        # Both translated capsules overlap the original straight section.
        for sign in (-1, 1):
            shift = gp_Trsf()
            shift.SetTranslation(gp_Vec(*[(b-a)*sign*extra/(2*pitch) for a, b in zip(*ends)]))
            cutter = BRepBuilderAPI_Transform(tool, shift, True).Shape()
            shape = _boolean(BRepAlgoAPI_Cut(shape, cutter))
    actual = _volume(solid) - _volume(shape)
    result.update(removed_mm3=actual, expected_mm3=expected)
    if not math.isclose(actual, expected, abs_tol=1e-6, rel_tol=1e-7):
        return dict(result, issues=["cut_volume_mismatch"])
    if expected:
        unify = ShapeUpgrade_UnifySameDomain(shape, True, True, False)
        unify.Build()
        from OCP.TopAbs import TopAbs_COMPOUND
        from OCP.TopoDS import TopoDS_Iterator

        shape = unify.Shape()
        while shape.ShapeType() == TopAbs_COMPOUND:
            children = TopoDS_Iterator(shape)
            if not children.More():
                return dict(result, issues=["empty_cut"])
            shape = children.Value()
            children.Next()
            if children.More():
                return dict(result, issues=["split_cut"])
        _require_solid(shape)
    revised = [row for row, _ in _slots(shape, measure_web=True)]
    if len(revised) != len(slots):
        return dict(result, issues=["slot_count_changed"])
    fit = screen_mount(revised, mount, _retained_bores(shape, revised, mount))
    result["bounded"] = fit["bounded"]
    if fit["issues"]:
        return dict(result, issues=["travel_recheck_failed"])
    slot_axes = [axis for axis in fit["axes"] if axis["plate_opening"] == "slot"]
    for change, axis in zip(result["changes"], slot_axes, strict=True):
        old = slots[change["original_index"]][0]
        new = revised[axis["candidates"][0]["slot_index"]]
        if (math.dist(old["center_mm"], new["center_mm"]) > _TOL
                or abs(old["width_mm"] - new["width_mm"]) > _TOL
                or abs(new["length_mm"] - old["length_mm"] - change["pitch_increase_mm"]) > _TOL):
            return dict(result, issues=["changed_slot_identity"])
        for key, row in (("original", old), ("trial", new)):
            change[key] = [opening["web_mm"] for opening in row["openings"]]
        minimum = min(x for gaps in change["trial"] for x in gaps.values() if x is not None)
        change["web_margin_mm"] = minimum - req.web_loss_mm - req.min_web_mm
        if change["web_margin_mm"] < 0 and "insufficient_web" not in result["issues"]:
            result["issues"].append("insufficient_web")
    return result


def compare_slots(before, after, mount=None):
    from copy import deepcopy

    same = before == after
    first = _read(before)
    second = first if same else _read(after)
    web = mount and mount.limits and mount.limits.web_trial
    left = _slots(first, measure_web=bool(web))
    right = left if same else _slots(second, measure_web=bool(web))
    if not left and not right:
        raise ValueError("no supported through slots")
    removed, added = _unmatched(left, right), _unmatched(right, left)
    # Fill each changed slot on its own part only. Cutting both shapes at
    # both sites could erase unrelated pockets hidden under the new slots.
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    a, b = first, second
    for _, tool in removed:
        a = _boolean(BRepAlgoAPI_Fuse(a, tool))
    for _, tool in added:
        b = _boolean(BRepAlgoAPI_Fuse(b, tool))
    delta = _volume(second)-_volume(first)
    expected = sum(row["volume_mm3"] for row, _ in removed)-sum(row["volume_mm3"] for row, _ in added)
    residual = [False, False] if same else [_residual(a, b), _residual(b, a)]
    issues = []
    if removed or added:
        issues.append("slot_layout_changed")
    if any(residual) or not math.isclose(delta, expected, abs_tol=.0001, rel_tol=0):
        issues.append("unexplained_geometry")
    rows = [row for row, _ in left]
    result = dict(before=rows, after=deepcopy(rows) if same else [row for row, _ in right],
                removed=[row for row, _ in removed], added=[row for row, _ in added],
                delta_volume_mm3=delta, slot_delta_mm3=expected, residual_after_slot_fill=residual,
                issues=issues, status="hold", production_release=False)

    if mount is not None:
        from ..slot_mount import screen_mount

        result["mount"] = {"request": mount.model_dump(mode="json")}
        for side, solid, slots in (("before", first, left), ("after", second, right)):
            reuse = same and side == "after"
            check = (deepcopy(result["mount"]["before"]) if reuse else
                     screen_mount(result[side], mount, _retained_bores(solid, result[side], mount)))
            if web and not reuse:
                trial = _trial(solid, slots, mount, check)
                check["web_trial"] = trial
                if trial["issues"]:
                    check["issues"].append("web_trial_review")
            result["mount"][side] = check
            if check["issues"]:
                result["issues"].append(side + "_mount_review")
    return result


def compare_slot_labels(slots, lines):
    """Only standalone quantity × width × overall length through-callouts."""
    import re
    from collections import Counter

    number = r"([0-9]{1,6}(?:[.][0-9]{1,6})?)"
    pattern = re.compile(r"([1-9][0-9]{0,3}) *[xX×] *"+number+r" *[xX×] *"+number+r" *完全贯穿")
    expected = Counter((round(row["width_mm"], 6), round(row["length_mm"], 6)) for row in slots)
    printed, candidates = Counter(), []
    for line in lines:
        match = pattern.fullmatch(line.strip())
        if not match:
            continue
        count, width, length = match.groups()
        printed[float(width), float(length)] += int(count)
        candidates.append(line.strip())
    return dict(status="unread" if not candidates else "candidate_match" if printed == expected else "different",
                candidates=candidates, groups=[dict(width_mm=w, length_mm=l, geometry=expected[w, l],
                                                    labelled=printed[w, l]) for w, l in sorted(expected.keys() | printed.keys())],
                scope="quantity_width_overall_length_only", production_release=False)


def purchase_labels(slots, data):
    from contextlib import closing

    import pypdfium2 as pdfium
    from ..pdf_delivery import _PDFIUM_LOCK

    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
        if len(doc) != 1:
            raise ValueError("expected one drawing sheet")
        with closing(doc[0]) as page, closing(page.get_textpage()) as text:
            return compare_slot_labels(slots, text.get_text_bounded().splitlines())
