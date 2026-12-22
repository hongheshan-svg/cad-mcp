"""Inverse sizing of straight slots for a common planar translation envelope."""
from decimal import Decimal, ROUND_CEILING, localcontext
from itertools import combinations, product
import math
from typing import Annotated, Literal

from pydantic import Field, WithJsonSchema, model_validator

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.profile_clearance import rounded_boundary, segment_distance
from .ir.resolve import resolve_part
from .ring_plate import RingFile, _Loss, _Score, _Size
from .rules import check_part
from .selection_order import Priorities, shortlist
from .slot_layout import Position
from .slot_pattern_motion import _axis, _decimal, _local

Point = tuple[Position, Position]


class PlateTrack(Strict):
    group: Label
    centers_mm: list[Point] = Field(min_length=1, max_length=32, description="槽中心，板的顶面坐标")
    rod_centers_mm: list[Point] = Field(min_length=1, max_length=32, description="对应杆的零位中心，同一板坐标系")
    angle_deg: Position
    rod_max_mm: _Size
    width_error_mm: _Loss
    pitch_error_mm: _Loss
    slot_position_mm: tuple[_Loss, _Loss]
    rod_position_mm: tuple[_Loss, _Loss]
    clearance_mm: _Loss
    existing_width_mm: _Size | None = None
    existing_pitch_mm: _Size | None = None

    @model_validator(mode="after")
    def complete(self):
        if len(self.centers_mm) != len(self.rod_centers_mm):
            raise ValueError("each slot requires one corresponding rod center")
        if (self.existing_width_mm is None) != (self.existing_pitch_mm is None):
            raise ValueError("existing slot requires both width and end center distance")
        return self


class PlateMethod(Strict):
    code: Label
    widths_mm: dict[Label, _Size]
    round_groups: list[Label] = Field(default_factory=list, max_length=12, description="允许以直通圆孔试算的新增孔组")
    basis: Label
    safety: Literal["unknown", "pass", "fail"] = "unknown"
    residual_risk: _Score | None = None
    total_cost_minor: _Score | None = None
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None


class AdjustablePlate(Strict):
    basis: Label
    blank: Annotated[PartSpec, WithJsonSchema({"type": "object", "description": "不含长槽、保留圆孔的矩形板 PartSpec"})]
    tracks: list[PlateTrack] = Field(min_length=1, max_length=12)
    vertices_mm: list[Point] = Field(min_length=1, max_length=32, description="板位移目标顶点，自动含零位及凸包内部")
    methods: list[PlateMethod] = Field(min_length=1, max_length=24)
    currency: str = Field(pattern="^[A-Z]{3}$")
    pitch_step_mm: _Size = Field(ge=.0001)
    min_web_mm: _Size = Field(description="长槽到边缘及其他开口所需余壁")
    retained_web_mm: _Size = Field(description="保留圆孔组自身所需余壁，包括螺纹大径")
    outline_loss_mm: _Loss
    retained_hole_loss_mm: _Loss = Field(description="保留孔因孔口、直径及位置偏差损失的径向余量")
    reference: RingFile | None = None
    reference_shift_mm: tuple[Position, Position, Position] = (0, 0, 0)
    trial_code: Label | None = None

    @model_validator(mode="after")
    def complete(self):
        groups = {t.group for t in self.tracks}
        if (len(groups) != len(self.tracks) or sum(len(t.centers_mm) for t in self.tracks) > 48
                or groups.intersection(h.name for h in self.blank.features)):
            raise ValueError("use distinct group names and at most 48 slots")
        codes = {m.code for m in self.methods}
        if len(codes) != len(self.methods) or (self.trial_code and self.trial_code not in codes):
            raise ValueError("duplicate methods or unknown trial code")
        if any(set(m.widths_mm) != groups for m in self.methods):
            raise ValueError("each method must specify one width per track group")
        new = {t.group for t in self.tracks if t.existing_pitch_mm is None}
        if any(not set(m.round_groups) <= new or len(set(m.round_groups)) != len(m.round_groups)
               for m in self.methods):
            raise ValueError("round alternatives require distinct new groups")
        if not self.reference and any(self.reference_shift_mm):
            raise ValueError("reference shift requires a STEP sample")
        return self


def _corners(req, track):
    axis = _axis(track.angle_deg)
    errors = [_decimal(a)+_decimal(b) for a, b in zip(track.rod_position_mm, track.slot_position_mm)]
    for i, (rod, slot) in enumerate(zip(track.rod_centers_mm, track.centers_mm, strict=True)):
        rel = [_decimal(r)-_decimal(s) for r, s in zip(rod, slot)]
        for dx, dy in [(0., 0.), *req.vertices_mm]:
            for sx, sy in product((-1, 1), repeat=2):
                x = rel[0]-_decimal(dx)+sx*errors[0]
                y = rel[1]-_decimal(dy)+sy*errors[1]
                along, across = _local((x, y), axis)
                yield abs(along), abs(across), (i, dx, dy, sx, sy)


def _witness(where):
    i, dx, dy, sx, sy = where
    return dict(slot_index=i, translation_mm=[dx, dy], error_sign_xy=[sx, sy])


def _size(track, corners, width, step, fixed=False, round_hole=False):
    # The allowed rod center set is convex. Checking the sums of every
    # translation vertex and relative error corner covers the continuous hull.
    tol = _decimal(track.pitch_error_mm)
    gap = _decimal(track.clearance_mm)
    radius = (_decimal(width)-_decimal(track.width_error_mm)-_decimal(track.rod_max_mm))/2
    usable = radius-gap
    if round_hole:
        distance, at = max(((a*a+b*b, p) for a, b, p in corners), key=lambda pair: pair[0])
        minimum = _decimal(track.rod_max_mm)+_decimal(track.width_error_mm)+2*(gap+distance.sqrt())
        valid = usable >= 0 and distance <= usable**2
        return dict(kind="round", width_mm=width, minimum_width_mm=float(minimum), pitch_mm=0.,
                    overall_mm=width, remaining_gap_mm=float(radius-distance.sqrt()), critical=_witness(at),
                    holds=[] if valid else ["round_clearance"])
    _, across, where = max(corners, key=lambda a: a[1])
    minimum = _decimal(track.rod_max_mm)+_decimal(track.width_error_mm)+2*(gap+across)
    row = dict(kind="slot", width_mm=width, minimum_width_mm=float(minimum), limiting_width=_witness(where), holds=[])
    if track.existing_width_mm and width < track.existing_width_mm:
        row["holds"].append("would_add_material")
    if across > usable:
        row["holds"].append("transverse_clearance")
        return row
    need, witness = max(((a-((usable-b)*(usable+b)).sqrt(), p) for a, b, p in corners),
                        key=lambda pair: pair[0])
    need = max(Decimal(0), 2*need)+tol
    pitch = _decimal(track.existing_pitch_mm or 0)
    if not fixed and (pitch < need or pitch <= tol):
        pitch = max((need/step).to_integral_value(rounding=ROUND_CEILING), tol//step+1)*step
    # Re-evaluate the serialized CAD value, independent of the inverse formula.
    pitch = _decimal(float(pitch))
    row.update(pitch_mm=float(pitch), overall_mm=float(pitch+_decimal(width)),
               minimum_pitch_mm=float(need), limiting_pitch=_witness(witness))
    if pitch <= tol:
        row["holds"].append("no_straight_segment")
        return row
    half = (pitch-tol)/2
    dist, at = max(((max(0, a-half)**2+b*b, p) for a, b, p in corners), key=lambda pair: pair[0])
    row.update(remaining_gap_mm=float(radius-dist.sqrt()), critical=_witness(at))
    if dist > usable**2:
        row["holds"].append("stroke")
    return row


def _blank(req):
    p = resolve_part(req.blank)
    if (p.base_type != "extrude" or p.profile.shape not in ("rect", "polygon")
            or p.pockets or p.bosses or p.finishes or len(req.blank.features) != len(p.holes)
            or sum(len(h.instances) for h in p.holes) > 128
            or any(h.type not in ("tapped", "simple", "clearance") or not h.through
                   or h.face != "top" or h.at is not None or h.csink or h.drill_point_depth for h in p.holes)):
        raise ValueError("use plain rectangular or polygonal stock with only retained top through bores")
    return p


def _spec(req, sizing):
    data = req.blank.model_dump(mode="json", exclude_none=True)
    for track in req.tracks:
        if track.group not in sizing:
            continue
        row = sizing[track.group]
        if row.get("kind") == "round":
            error = track.width_error_mm
            data["features"].append(dict(feature="hole", type="simple", name=track.group, face="top",
                                         size=row["width_mm"], positions=track.centers_mm,
                                         diameter_tolerance=dict(lower=-error, upper=error) if error else None))
            continue
        data["features"].append(dict(feature="hole", type="slot", name=track.group, face="top",
                                     size=row["width_mm"], slot_length=row["pitch_mm"],
                                     positions=track.centers_mm, slot_angle=track.angle_deg))
    return PartSpec.model_validate(data)


def original_plate(req):
    return _spec(req, {t.group: dict(width_mm=t.existing_width_mm, pitch_mm=t.existing_pitch_mm)
                       for t in req.tracks if t.existing_width_mm})


def _web(req, plate, tracks):
    measure, _ = rounded_boundary(plate.profile, plate.thickness, ())
    points, distances, fixed = [], [], []
    for h in plate.holes:
        for inst in h.instances:
            name = f"{h.name}[{inst.index}]"
            a, b, radius = h.capsule(inst)
            if h.name in tracks:
                t = tracks[h.name]
                # Upper stock-removal envelope, with a disk enclosing the
                # slot location error box. Pitch error acts along its axis.
                radius += t.width_error_mm/2 + math.hypot(*t.slot_position_mm)
                ux, uy = map(float, _axis(t.angle_deg))
                u, v = inst.uv
                half = (h.slot["length"]+t.pitch_error_mm)/2 if h.slot else 0.
                a, b = (u-half*ux, v-half*uy), (u+half*ux, v+half*uy)
                wall, edge = measure(a, b)
                distances.append((wall-radius-req.outline_loss_mm, name, "perimeter_"+edge))
            else:
                radius = max(radius, h.nominal/2)+req.retained_hole_loss_mm
                if h.diameter_tolerance:
                    radius += max(0., h.diameter_tolerance[1])/2
                wall, edge = measure(a, b)
                fixed.append((wall-radius-req.outline_loss_mm, name, "perimeter_"+edge))
            points.append((name, a, b, radius, h.name in tracks))
    for (i, a, b, s, moving), (j, c, d, r, other) in combinations(points, 2):
        target = distances if moving or other else fixed
        target.append((segment_distance(a, b, c, d)-s-r, i, j))

    def worst(rows, required):
        margin, first, second = min(rows)
        return dict(minimum_mm=margin, first=first, second=second, required_mm=required)

    return worst(distances, req.min_web_mm), worst(fixed, req.retained_web_mm) if fixed else None


def _variant(req, tracks, corners, method):
    rows = {k: _size(t, corners[k], method.widths_mm[k], _decimal(req.pitch_step_mm),
                     round_hole=k in method.round_groups)
            for k, t in tracks.items()}
    holds = sorted({error for row in rows.values() for error in row["holds"]})
    if method.safety == "fail":
        holds.append("safety_failed")
    report = dict(code=method.code, groups=rows, holds=holds, review=method.model_dump(mode="json"))
    if holds:
        return report, None
    spec = _spec(req, rows)
    p = resolve_part(spec)
    web, retained = _web(req, p, tracks)
    findings = check_part(p)
    report.update(web=web, retained=retained, findings=findings, volume_mm3=p.volume_mm3)
    if retained and retained["minimum_mm"] < req.retained_web_mm-1e-8:
        holds.append("retained_web")
    if web["minimum_mm"] < req.min_web_mm-1e-8:
        holds.append("web")
    if any(row["severity"] == "error" for row in findings):
        holds.append("part_rules")
    return report, None if holds else spec


def _steps(spec, tracks):
    p = resolve_part(spec)
    model = dict(spec=spec.model_dump(mode="json", exclude_none=True), expect=dict(
        bbox_mm=list(p.bbox.size), bbox_tol_mm=.001, volume_mm3=p.volume_mm3, volume_tol_mm3=.01))
    notes = ["试验件，禁止投产。", "调节范围须结合定位杆、周边件与公差复核。"]
    if any(h.slot for h in p.holes):
        notes.append("槽长按两端圆心距标注。")
        for h in p.holes:
            if not h.slot:
                continue
            track = tracks[h.name]
            s = h.slot
            if track.width_error_mm or track.pitch_error_mm:
                width_tol = f"±{track.width_error_mm:g}" if track.width_error_mm else ""
                pitch_tol = f"±{track.pitch_error_mm:g}" if track.pitch_error_mm else ""
                notes.append(f'槽宽 {s["width"]:g}{width_tol}，端圆心距 {s["length"]:g}{pitch_tol} mm，'
                             f'顶面槽向 {s["angle"] % 180:g}°。')
    drawing = DrawingSpec(model=p.name, sheet="A3", sections="auto", notes=notes,
                          title_block=dict(designer="AI", revision="TRIAL"))
    return [model, dict(spec=drawing.model_dump(mode="json", exclude_none=True), expect=dict(pdf_pages=1))]


def design_adjustable_plate(req: AdjustablePlate):
    _blank(req)
    tracks = {t.group: t for t in req.tracks}
    with localcontext() as ctx:
        ctx.prec = 40
        corners = {k: list(_corners(req, t)) for k, t in tracks.items()}
        existing = {k: _size(t, corners[k], t.existing_width_mm, _decimal(req.pitch_step_mm), fixed=True)
                    for k, t in tracks.items() if t.existing_width_mm}
        variants = {m.code: _variant(req, tracks, corners, m) for m in req.methods}
    feasible = {k: spec for k, (_, spec) in variants.items() if spec}
    scores = {m.code: Priorities(m.residual_risk, m.total_cost_minor, m.manufacturing_difficulty,
                                 m.installation_difficulty) for m in req.methods
              if m.code in feasible and m.safety == "pass" and m.residual_risk is not None}
    review = shortlist(scores, cost_field="total_cost_minor")
    if missing := sorted(set(feasible)-set(scores)):
        review.update(status="incomplete_safety_review", preferred=[], criterion="residual_risk",
                      comparisons=[], missing=missing)
    elif warnings := [k for k in feasible if any(r["severity"] == "warning" for r in variants[k][0]["findings"])]:
        review.update(status="part_review_required", preferred=[], comparisons=[], missing=warnings)
    # A trial is allowed to retain the most material even without price or safety evidence.
    code = req.trial_code
    if code is None and feasible:
        code = max(review["preferred"] or feasible, key=lambda k: variants[k][0]["volume_mm3"])
    trial = feasible.get(code)
    return dict(ok=True, basis=req.basis, existing=existing, methods={k: row for k, (row, _) in variants.items()},
                currency=req.currency, selection_review=review, trial_candidates=list(feasible),
                trial_code=code if trial else None, trial_steps=_steps(trial, tracks) if trial else [],
                coverage="convex_hull_including_zero", thread_verified=False, native_verified=False,
                purchase_authorized=False, motion_authorized=False, production_release=False,
                unresolved=["杆和槽的角度误差、邻件、压紧和密封", "保留孔的加工状态、材料、成本及供货依据"])
