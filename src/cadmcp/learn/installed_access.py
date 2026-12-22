"""Check straight installation paths around one adjusted solid in the captured assembly."""
import math

from ..ir.assembly_resolve import invert_rigid, matmul, translate
from ..locknut_access import EPS, _flats, _pose, screen_access
from .axial_trial import _box, _lower_bound
from .space_ring import _solid
from .step_pair import _bounds, _mounted, _read


def _drawing(report):
    from ..detailing import check_drawing, plan_part_drawing
    from ..errors import CadError
    from ..ir import DrawingSpec, PartSpec
    from ..ir.resolve import resolve_part
    from ..rules import check_part, summarize

    specs = report.pop("specs")
    part = resolve_part(PartSpec(**specs["part"]))
    results = report["drawing_checks"] = []
    for scale in (2., 1., .5):
        sheet = DrawingSpec(**dict(specs["drawing"], scale=scale, part_left_reserve_mm=25,
                                   views=[dict(type=k) for k in ("front", "top", "left")]
                                   + [dict(type="iso", scale=.65*scale)])).for_ai()
        try:
            plan = plan_part_drawing(sheet, part, frame_left_mm=25)
        except CadError as exc:
            results.append(dict(scale=scale, error=str(exc)))
            continue
        rules = summarize(check_part(part)+check_drawing(plan))
        results.append(dict(scale=scale, rules=rules))
        if rules["passed"] and not rules["warnings"]:
            report["trial"] = dict(part=specs["part"], drawing=sheet.planning_payload())
            report["rules"] = rules
            return
    report["issues"].append("drawing_or_part_rules")


class AccessScene:
    """Re-screen the entire inventory for each path, sharing already placed parts."""

    def __init__(self, scene, checks, placed, selected, index, frame):
        self.scene = scene
        self.checks = checks
        self.placed = placed
        self.selected = selected, index
        self.frame = frame

    def neighbors(self, envelope, reserve):
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.gp import gp_Pnt

        definitions, _, _, bounds = self.scene
        selected, index = self.selected
        solids, inventory = {}, {}
        for role in sorted(bounds):
            if not any(_lower_bound(b, self.frame, envelope) <= reserve+EPS for b in bounds[role]):
                continue
            digest, cfg, _ = definitions[role]
            ref = self.checks.refs.get((digest, cfg))
            if ref and role not in self.placed:
                self.placed[role] = self.checks.placed(self.scene, role)
            boxes = [_box(obj) for obj in self.placed[role]] if ref else bounds[role]
            for j, box in enumerate(boxes):
                if (role == selected and j == index
                        or _lower_bound(box, self.frame, envelope) > reserve+EPS):
                    continue
                if len(inventory) >= 64:
                    raise ValueError("too many neighbors on the access path")
                label = f"obstacle{len(inventory)+1}"
                inventory[label] = dict(instance=role, native_sha256=digest, configuration=cfg,
                                        bounds_mm=box, proxy=not ref, step_index=j+1 if ref else None,
                                        step_sha256=ref.sha256 if ref else None)
                solids[label] = (self.placed[role][j] if ref else
                                 BRepPrimAPI_MakeBox(gp_Pnt(*box[:3]), gp_Pnt(*box[3:])).Shape())
        return solids, inventory

    def exit_span(self, adjusted, pose):
        """Support of every installed box along withdrawal, measured from the open end."""
        role, chosen = self.selected
        origin = [row[3] for row in pose[:3]]
        axis = [row[0] for row in pose[:3]]

        def extent(box):
            return math.fsum(d*(box[i+3 if d > 0 else i]-origin[i]) for i, d in enumerate(axis))

        # Include the adjusted body in place of its saved pose, plus every
        # sibling. STEP order may differ from native body enumeration.
        spans = [extent(_box(adjusted))]
        spans.extend(extent(_box(obj)) for j, obj in enumerate(self.placed[role]) if j != chosen)
        spans.extend(extent(box) for name, boxes in self.scene[3].items() if name != role for box in boxes)
        return max(spans)


def ring_access(scene, request, ring, adjusted, sample):
    """The exact union of axial translates has the original radii and extended length."""
    result = []
    for length in request.withdrawals_mm:
        row = dict(withdrawal_mm=length, scope="straight_annular_sweep", motion_authorized=False,
                   status="unresolved", incomplete=True)
        result.append(row)
        if not ring["trial"]:
            row["reason"] = "no_verified_static_trial"
            continue
        matrix = ring["transform_mm"]
        diameter = ring["selected_outer_mm"]
        z = matmul(scene.frame, matrix)[2][3]
        start = min(0., length)
        span = request.length_mm+abs(length)
        envelope = (diameter/2, z+start, z+start+span)
        fixed, inventory = scene.neighbors(envelope, request.reserve_mm)
        fixed["adjusted"] = adjusted
        sweep = _solid(request.model_copy(update={"length_mm": span}), diameter)
        full = _mounted(sweep, matmul(matrix, translate(0, 0, start))[:3])
        end_matrix = matmul(matrix, translate(0, 0, length))
        end = _mounted(_solid(request, diameter), end_matrix[:3])
        blocked, unknown, evidence = [], [], {}
        for name, other in fixed.items():
            proxy = name != "adjusted" and inventory[name]["proxy"]
            entry = sample(end, other)
            swept = sample(full, other)
            evidence[name] = dict(endpoint=entry, sweep=swept)
            # A swept common volume is an occupied region, not penetration at a pose.
            if any(s["status"] in ("unresolved", "conflicting_zero") for s in (entry, swept)):
                unknown.append(name)
            elif (swept["distance_mm"] > entry["distance_mm"]+EPS or
                  swept["overlap_mm3"]+EPS < entry["overlap_mm3"]):
                unknown.append(name)
            elif swept["distance_mm"] <= request.reserve_mm+EPS:
                (unknown if proxy else blocked).append(name)
        row.update(status="blocked" if blocked else "unresolved" if unknown else "clear_segment",
                   incomplete=bool(unknown), end_transform_mm=end_matrix, inventory=inventory,
                   evidence=evidence, blockers=blocked, unresolved=unknown)
    return result


def fork_access(scene, q, adjusted, saved):
    """Map the existing +X hexagon check to the selected world axis and back."""
    # (Z, X, Y) is a cyclic permutation, preserving handedness.
    frame = [scene.frame[i] for i in (2, 0, 1, 3)]
    back = invert_rigid(frame)
    nut = _mounted(adjusted, frame[:3])
    lo, hi = _bounds(nut)
    center = (lo[0]+hi[0])/2
    spans, withdrawals = {}, {}
    for angle, _, _ in _flats(nut, (0., 0.))[1]:
        pose = matmul(back, _pose(q, [center, 0., 0.], angle))
        spans[angle] = scene.exit_span(adjusted, pose)
        travel = q.withdrawal_mm
        if q.outside_margin_mm is not None:
            travel = max(travel, math.ceil((spans[angle]+q.outside_margin_mm+EPS)*1000)/1000)
        if travel > 2000:
            raise ValueError("extended withdrawal exceeds 2000 mm")
        withdrawals[angle] = travel
    r = math.hypot(max(q.nose_mm, abs(q.length_mm+max(withdrawals.values())-q.nose_mm)), q.width_mm/2)
    envelope = (r, center-q.thickness_mm/2, center+q.thickness_mm/2)
    fixed, inventory = scene.neighbors(envelope, q.clearance_mm)
    local = {name: _mounted(shape, frame[:3]) for name, shape in fixed.items()}
    report = screen_access(q, nut, (0., 0.), local, saved, withdrawals=withdrawals,
                           cover_flats_only=q.cover_flats_only)
    report.update(offset_mm=q.offset_mm, inventory=inventory, local_to_assembly_mm=back, incomplete=False)
    candidates = []
    for direction in report["directions"]:
        angle = direction["angle_deg"]
        pose = matmul(back, _pose(q, report["axis_mm"], angle))
        direction["assembly_pose_mm"] = pose
        direction["withdrawn_pose_mm"] = matmul(pose, translate(withdrawals[angle], 0., 0.))
        direction["assembly_projection_mm"] = spans[angle]
        direction["outside_gap_mm"] = withdrawals[angle]-spans[angle]
        direction["outside_assembly"] = direction["outside_gap_mm"] > EPS
        unresolved = []
        for hit in direction["obstructions"]:
            if inventory[hit["neighbor"]]["proxy"]:
                unresolved.append(hit["neighbor"])
        for check in direction["swings"].values():
            if check["status"] == "unresolved":
                report["incomplete"] = True
            if check["status"] == "blocked" and inventory[check["obstacle"]]["proxy"]:
                unresolved.append(check["obstacle"])
        direction["unresolved_bounds"] = sorted(set(unresolved))
        if unresolved:
            report["incomplete"] = True
        if angle in report.get("bidirectional_deg", []) and direction["nut_gap_mm"] > q.clearance_mm+EPS:
            candidates.append(angle)
    report["candidate_angles_deg"] = candidates
    report["outside_candidate_angles_deg"] = [d["angle_deg"] for d in report["directions"]
                                              if d["outside_assembly"] and d["angle_deg"] in candidates]
    report["outside_margin_mm"] = q.outside_margin_mm
    report["cover_flats_only"] = q.cover_flats_only
    if not candidates:
        if not report["issues"]:
            report["issues"].append("insufficient_nut_clearance")
        report.pop("specs", None)
    else:
        _drawing(report)
        if "trial" in report:
            report["status"] = "space_trial"
    return report


def compare_forks(scene, q, cases, load):
    """One outline must work in each requested case, possibly at different approach angles."""
    saved = _read(load(q.saved)) if q.saved else None
    results = []
    for lead, angle, nut in cases:
        result = fork_access(scene, q, nut, saved)
        result.update(signed_lead_mm=lead, rotation_deg=angle)
        results.append(result)
    first, *others = results
    if not others:
        return first
    candidate = first.get("trial")
    common = candidate is not None and all(row.get("trial") == candidate for row in others)
    if not common:
        first.pop("trial", None)
        first["issues"].append("no_common_fork_trial")
        first["status"] = "hold"
    for row in others:
        row.pop("trial", None)
    first.update(alternatives=others, common_trial=common,
                 incomplete=any(row["incomplete"] for row in results),
                 outside_in_all_cases=common and all(bool(row["outside_candidate_angles_deg"]) for row in results))
    return first
