"""Bind a split parallel gripper to a stored assembly at one translated stage."""
from itertools import combinations
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.assembly_resolve import invert_rigid, translate
from .ir.common import Strict
from .jaw_fit import EPS, _audit, _interface
from .learn.body_motion import _match
from .learn.cycle_solids import PairTrial, _measure
from .learn.layout_neighbors import PairChecks
from .learn.step_pair import _bounds, _common, _mounted
from .slot_layout import Length


class StrokeReference(Strict):
    model: Label
    source: Label = Field(description="厂家型号、样本版次和行程栏依据")
    stroke_mm: Length
    unit: Literal["symmetric_pair", "per_jaw"]
    available_mm: float | None = Field(default=None, strict=True, ge=0, le=1e6,
        description="实装导出位至开限位的单侧可用量下界，已扣损失和误差")
    available_basis: Label | None = None

    @model_validator(mode="after")
    def limits(self):
        if (self.available_mm is None) != (self.available_basis is None):
            raise ValueError("supply installed travel and evidence together")
        if self.available_mm is not None and self.available_mm > self.per_jaw:
            raise ValueError("installed travel exceeds the declared single-side stroke")
        return self

    @property
    def per_jaw(self):
        return self.stroke_mm/(2 if self.unit == "symmetric_pair" else 1)


class GripperPose(PairTrial):
    stage: Label
    pose_at: Literal["start", "end"] = "end"
    drive: Label = Field(description="三实体双孔座气爪的实例路径，本体留在原属组")
    fingers: tuple[Label, Label] = Field(description="两只夹爪实例路径，分别与对应滑块同组")
    product: Label
    mouth_mm: Length = Field(description="滑块安装面孔口直径，含入口倒角")
    clearance_mm: Length = Field(description="夹爪配合安装面上的两个通孔孔口直径")
    seat_mode: Literal["as_saved", "align_outward"] = Field(default="as_saved",
        description="仅当两个安装面均对孔且对称外离时，可在试装中单独修正滑块起点，不改原装配")
    support_mm2: Length | None = Field(default=None, description="单侧安装面最小支承面积。缺失只检查有无面接触")
    exports: list[RouteExport] = Field(min_length=3, max_length=4)
    catalog: StrokeReference
    close_probe_mm: Length = Field(description="从源姿态和试装起点分别向内试算的单侧闭合余程，仅查滑块互碰，禁止下发")

    @model_validator(mode="after")
    def scope(self):
        if len(set(self.paths)) != 4:
            raise ValueError("require four different gripper occurrences")
        if self.close_probe_mm > self.catalog.per_jaw:
            raise ValueError("closure probe exceeds nominal stroke")
        return self

    @property
    def paths(self):
        return (self.drive, *self.fingers, self.product)


def _displacement(direction, base, moving):
    vector = [float(x-y) for x, y in zip(moving, base)]
    travel = sum(x*y for x, y in zip(vector, direction))
    if math.dist(vector, [travel*x for x in direction]) > EPS:
        raise ValueError("slider translation differs from the local opening axis")
    return travel


def _check_stroke(spec, displacements):
    ref = spec.catalog
    max_open = max(0., *displacements)
    min_open = min(0., *displacements)
    issues = []
    if max_open-min_open > ref.per_jaw:
        issues.append("exceeds_nominal_stroke")
    if ref.available_mm is None:
        issues.append("opening_limit_not_verified")
    elif max_open > ref.available_mm:
        issues.append("insufficient_available_opening")
    if min_open < -EPS:
        issues.append("travel_inside_export_not_verified")
    return dict(reference=ref.model_dump(mode="json"), nominal_per_jaw_mm=ref.per_jaw,
                requested_span_mm=max_open-min_open, requested_open_from_export_mm=max_open,
                remaining_nominal_mm=ref.per_jaw-(max_open-min_open), issues=issues)


def _seating(spec, local, seats, fingers):
    from types import SimpleNamespace

    req = SimpleNamespace(clearance_mm=spec.clearance_mm, support_mm2=spec.support_mm2 or EPS)
    initial = _audit(req, local, seats, fingers)
    shift = 0.
    aligned = initial
    if spec.seat_mode == "align_outward" and not initial["seated"]:
        left, right = initial["sides"]
        if any(set(r["issues"])-{"seat_gap", "support_area"} or r.get("face_gap_mm", 0.) <= EPS
               for r in (left, right)) or abs(left["face_gap_mm"]-right["face_gap_mm"]) > EPS:
            raise ValueError("require two symmetric outward seat gaps with matching axes and no interference")
        shift = round((left["face_gap_mm"]+right["face_gap_mm"])/2, 9)
        adjusted = local.copy()
        for sign, (i, _, _) in zip((-1, 1), seats):
            adjusted[i] = _mounted(local[i], translate(0, sign*shift, 0)[:3])
        aligned = _audit(req, adjusted, _interface(adjusted, spec.mouth_mm)[0], fingers)
    return dict(mode=spec.seat_mode, source=initial, trial=aligned, slider_offset_mm=shift,
                minimum_area_mm2=spec.support_mm2, assembly_source_modified=False)


def assess_pose(spec, scene, owners, body_groups, stages, load, *, imprint=None):
    definitions, matrices, _, boxes = scene
    if load is None or not set(spec.paths) <= owners.keys() or spec.stage not in stages:
        raise ValueError("missing gripper occurrence, stage or STEP loader")
    if any(definitions[k][2] != (3 if k == spec.drive else 1) for k in spec.paths):
        raise ValueError("require three drive bodies and one solid for each finger and product")
    checks = PairChecks(spec.exports, load)
    if checks.refs.keys() != {definitions[k][:2] for k in spec.paths}:
        raise ValueError("gripper exports must match captured digests and configurations")
    installed = {k: checks.placed(scene, k) for k in spec.paths}
    key = definitions[spec.drive][:2]
    local = checks.solids[key]
    seats, tip = _interface(local, spec.mouth_mm)
    mapping = _match(installed[spec.drive], boxes[spec.drive])
    base = owners[spec.drive]
    groups = [body_groups[spec.drive][mapping.index(i)] for i in range(3)]
    sliders = [i for i, _, _ in seats]
    if (len(set(groups)) != 3 or base in (groups[i] for i in sliders)
            or {groups[i] for i in sliders} != {owners[k] for k in spec.fingers}):
        raise ValueError("bind both fingers to their own sliders and keep the drive housing in its base group")
    axis = [row[1] for row in matrices[spec.drive][:3]]
    inverse = invert_rigid(matrices[spec.drive])
    by_group = {owners[k]: installed[k][0] for k in spec.fingers}
    fingers = [_mounted(by_group[groups[i]], inverse[:3]) for i in sliders]
    seat = _seating(spec, local, seats, fingers)
    correction = seat["slider_offset_mm"]
    travel = {}
    for name, offsets in stages.items():
        a, b = [_displacement(axis, offsets[base], offsets[groups[i]]) for i in sliders]
        if abs(a+b) > EPS:
            raise ValueError("expected symmetric slider translations relative to the housing")
        travel[name] = round((b-a)/2+correction, 9)
    stroke = _check_stroke(spec, [correction, *travel.values()])
    offsets = stages[spec.stage]
    shift = travel[spec.stage]
    if spec.pose_at == "start":
        index = list(stages).index(spec.stage)
        prior = list(stages)[index-1] if index else None
        shift = travel[prior] if prior else correction
        offsets = stages[prior] if prior else dict.fromkeys(offsets, (0., 0., 0.))
    if shift <= EPS:
        raise ValueError("choose an open pose with positive outward displacement")
    local_moves = [0.]*3
    for i, sign in zip(sliders, (-1, 1)):
        local_moves[i] = shift*sign
    plan = dict(source_sha256=key[0], configuration=key[1], bodies=[
        dict(box_mm=list(sum(_bounds(s), ())), dy_mm=dy) for s, dy in zip(local, local_moves)])
    # The inner faces of the guide are distinct from the mounting and gripping faces.
    left, right = [local[i] for i in sliders]
    separation = _bounds(right)[0][1]-_bounds(left)[1][1]
    probe = spec.close_probe_mm

    def overlap(delta):
        return _common(_mounted(left, translate(0, -delta, 0)[:3]),
                       _mounted(right, translate(0, delta, 0)[:3]))

    common = overlap(correction-probe)
    if common > 0:
        stroke["issues"].append("closure_probe_slider_overlap")
    stroke.update(per_stage_mm=travel, selected_per_jaw_mm=shift, slide_projection_gap_mm=separation,
                  trial_start_projection_gap_mm=separation+2*correction, close_probe_mm=probe,
                  source_close_probe_overlap_mm3=overlap(-probe) if correction else common,
                  close_probe_overlap_mm3=common)
    # The corrected reference changes only the sliders, never the fingers or product.
    shifts = {g: list(map(float, xyz)) for g, xyz in offsets.items()}
    drive_offsets = {i: [x+local_moves[i]*v for x, v in zip(shifts[base], axis)] for i in range(3)}
    # Rigid movement of the housing belongs in assembly placement, not in the copy.
    members = [(k, j, solid, drive_offsets[mapping[j]] if k == spec.drive else shifts[owners[k]]) for k in spec.paths
               for j, solid in enumerate([installed[k][i] for i in mapping] if k == spec.drive else installed[k])]
    pairs = []
    for (a, i, sa, da), (b, j, sb, db) in combinations(members, 2):
        result = _measure([sa], [sb], [da, db])
        pairs.append(dict(paths=[a, b], body_indices=[i, j], distance_mm=result["distance_mm"],
                          overlap_mm3=result["largest_body_overlap_mm3"], conflicts=result["conflicts"]))
    reasons = [s for s in stroke["issues"] if s in ("exceeds_nominal_stroke", "insufficient_available_opening")]
    if not seat["trial"]["seated"]:
        reasons.append("finger_seat_not_verified")
    if any(r["conflicts"] or r["overlap_mm3"] for r in pairs):
        reasons.append("pose_interference_or_conflict")
    for k in spec.fingers:
        index = groups.index(owners[k])
        pair = next(r for r in pairs if r["paths"] == [spec.drive, k] and r["body_indices"][0] == mapping.index(index))
        if pair["distance_mm"] is None or pair["distance_mm"] > EPS:
            reasons.append("missing_slider_contact")
    if any(r["distance_mm"] is not None and r["distance_mm"] <= EPS and r["paths"][1] == spec.product
           for r in pairs):
        stroke["issues"].append("product_still_touching")
    directions = dict(zip(sliders, (-1, 1)))
    initial = [[v*directions.get(i, 0)*correction for v in axis] for i in mapping]
    extra = {}
    if imprint is not None:
        from .finger_imprint import compare_imprints

        if reasons:
            raise ValueError("resolve gripper pose blockers before profiling fingers")
        paths = {owners[k]: k for k in spec.fingers}
        ordered = [paths[groups[i]] for i in sliders]
        obstacles = [(k, j, box, body_groups[k][j]) for k, rows in boxes.items() if k != spec.product
                     for j, box in enumerate(rows)]
        extra["imprint"] = compare_imprints(imprint, spec, ordered, owners, matrices, installed, stages,
                                             local, directions, tip, seat, stroke, obstacles, scene, load)
    return dict(stage=spec.stage, pose_at=spec.pose_at, offsets_mm=shifts, drive_copy=plan, drive=spec.drive,
                stroke=stroke, seating=seat, pairs=pairs, initial_body_shifts_mm=initial,
                axis_world=axis, pose_blockers=sorted(set(reasons)), status="review_required",
                production_release=False, purchase_authorized=False, motion_authorized=False, **extra,
                unresolved=["effective_grip_force_at_pressure_and_reach", "closing_stop_and_compliance",
                            "load_retention", "mount_and_fasteners", "continuous_motion"]
                           + (["required_seat_area"] if spec.support_mm2 is None else []))
