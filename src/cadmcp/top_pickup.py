"""Compare a seated side-grip trial to a pair of top cups in the same drive frame."""
import base64
import math
from types import SimpleNamespace
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.assembly_resolve import apply, invert_rigid, matmul, translate
from .jaw_pickup import Length
from .learn.step_pair import _mounted
from .learn.translation import check_translation
from .pickup_plate import PickupEnvelope, PickupPlate, _job, _trial_groups
from .pickup_vacuum import CupVacuum, load_case, pressure_screen
from .top_transfer import FeedTurn, plan_feed

Angle = Annotated[float, Field(strict=True, ge=-90., lt=90., allow_inf_nan=False)]


class TopTrial(PickupPlate):
    """No implied connection between the historic drive and the proposed head."""
    project: Label
    revision: Label
    options: list[PickupEnvelope] = Field(min_length=1, max_length=4)
    search: None = None
    duty: None = None
    feed_turn: FeedTurn | None = None
    angles_deg: list[Angle] = Field(min_length=1, max_length=12,
        description="从气爪 +Z 朝 -Y 转的试板排孔角度。板局部中心和孔位参数随板一起旋转")
    projection_mm: Length = Field(description="板底到杯唇平面的试算伸出量，杯体用等径包络，另核接头、气管与压缩")
    vacuum: dict[Label, CupVacuum] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def vacuum_options(self):
        if (set(self.vacuum) != {o.name for o in self.options}
                or len(set(self.angles_deg)) != len(self.angles_deg)
                or len(self.angles_deg)*len(self.patterns)*len(self.options) > 96):
            raise ValueError("use distinct angles, matched vacuum options and up to 96 layouts")
        for option in self.options:
            if option.capacity or (self.vacuum[option.name].effective_diameter_mm or 0.) > option.max_lip_mm:
                raise ValueError("specify capacity only with vacuum and use the registered footprint")
        return self


def _frame(angle):
    a = math.radians(angle)
    s, c = math.sin(a), math.cos(a)
    return [[0., -s, c, 0.], [0., -c, -s, 0.], [1., 0., 0., 0.], [0., 0., 0., 1.]]


def _loads(q, option, duty, head, row, frame, top):
    x, y = q.center_xy_mm
    pattern = q.patterns[row["pattern"]]
    relative = matmul(translate(-x-pattern.shift_x_mm, -y, -top), frame)
    center = apply(relative, head["center"])
    errors = [sum(abs(v)*e for v, e in zip(axis[:3], duty.lever_error_mm)) for axis in frame[:3]]
    mass = dict(sha256=duty.step_sha256, basis=duty.basis, center_mm=center,
                mass_upper_kg=head["mass"], center_error_mm=errors,
                center_z_bounds_mm=[center[2]-errors[2], center[2]+errors[2]])
    vac = q.vacuum[option.name]
    error = q.position_error_mm+row["maximum_play_mm"]
    horizontal, vertical = duty.horizontal_accel_mm_s2, duty.vertical_accel_mm_s2
    motions = {"normal": (horizontal, horizontal, vertical), "holding": (0., 0., 0.)}
    for key, stop in duty.loss_cases.items():
        h = max(horizontal, stop.horizontal_accel_mm_s2)
        motions["stop:"+key] = (h, h, max(vertical, stop.vertical_accel_mm_s2))
    cases = {k: load_case(duty, a, mass, pattern.pitch_mm, error, vac.capacity) for k, a in motions.items()}
    pressure = pressure_screen(vac, cases, option.max_lip_mm/2)
    if vac.loss and any(vac.loss.required_ms < stop.supported_ms for stop in duty.loss_cases.values()):
        pressure["issues"].append("loss_horizon_shorter_than_shared_duty")
    return dict(cases=cases, pressure=pressure, mass=mass)


def _trial(q, request, option, row, head, fixed, route, withdraw, export_step):
    moving = head["moving"]
    work = moving["Product"]
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .learn.bench_export import _roundtrip
    from .learn.pickup_trial import export_trial
    from .learn.step_change import _difference
    from .learn.step_pair import _read

    pattern = q.patterns[row["pattern"]]
    job, rules = _job(request, option, pattern)
    result = dict(rules=rules, option=option.name, pattern=row["pattern"], angle_deg=row["angle_deg"])
    if not rules["passed"]:
        return dict(result, status="drawing_held")
    raw, proof = export_trial(job["part"])
    frame = invert_rigid(_frame(row["angle_deg"]))
    height = row["plane_x_mm"]
    seat = matmul(frame, translate(*q.center_xy_mm, height+q.projection_mm))
    parts = {"Plate": _mounted(_read(raw), seat[:3])}
    for key, contact in zip(("Cup1", "Cup2"), row["contacts"], strict=True):
        x, y, z = contact["point_mm"]
        axis = gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1))
        cylinder = BRepPrimAPI_MakeCylinder(axis, max(option.max_lip_mm, option.stem_max_mm)/2, q.projection_mm)
        parts[key] = _mounted(cylinder.Shape(), frame[:3])
    reopened, scene = _roundtrip(dict(parts, Product=work))
    if any(not _difference(s, reopened[k])["same_solid"] for k, s in dict(parts, Product=work).items()):
        raise ValueError("changed pickup envelope on readback")
    from hashlib import sha256

    assembly = dict(sha256=sha256(scene).hexdigest(), solid_count=4, passed=True, drive_from_plate_mm=seat)
    if export_step:
        proof["step_base64"] = base64.b64encode(raw).decode("ascii")
        assembly["step_base64"] = base64.b64encode(scene).decode("ascii")
    if q.feed_turn:
        result["feed_turn"] = plan_feed(q.feed_turn, route, head["initial"], seat, reopened, fixed)
        if "turn_load" in row:
            result["feed_turn"]["turn_load"] = row["turn_load"]
    reopened.pop("Product")
    sweep = check_translation(reopened, fixed, [(0., 0., 0.), (withdraw, 0., 0.)],
                              route.clearance_mm+route.error_mm, route.checks_per_path)
    old_head = {k: v for k, v in moving.items() if k != "Product"}
    retained = check_translation(reopened, old_head, [(0., 0., 0.)]*2,
                                 route.clearance_mm+route.error_mm, route.checks_per_path)
    return dict(result, status="envelope_trial", plate=proof, layout=assembly, withdrawal=sweep,
                retained_head_at_seat=retained,
                spec=job, hole_pattern_mm=row["local_x_mm"], native_verified=False)


def compare_top(q, key, duty, head, fixed, route, withdraw, side, export_step):
    from .learn.tripod import _top

    work = head["moving"]["Product"]
    rows, candidates = [], []
    request = SimpleNamespace(pickup_plate=q, project=q.project, revision=q.revision,
                              variants=[SimpleNamespace(name=key)])
    result = dict(scope="seated_top_envelope_only", source=q.model_dump(mode="json"),
                  contact_step_sha256=head["sha256"], trials=rows,
                  common_interference_mm3=side["seated_overlap_mm3"], side_issues=side["issues"],
                  preferred=[], native_verified=False, purchase_authorized=False, lifting_verified=False,
                  motion_authorized=False, production_release=False, seal_verified=False,
                  pending=["seal", "cup_body_and_fittings", "mount", "loss_protection",
                           "process_and_orientation", "risk_cost_manufacturing_installation"])
    for angle in q.angles_deg:
        frame = _frame(angle)
        body = _mounted(work, frame[:3])
        try:
            top = _top(body)
        except ValueError as exc:
            return dict(result, status="unresolved_surface", reason=str(exc))
        batch = []
        for option, eligible in _trial_groups(request, [body], [top], batch, {}):
            for row in eligible:
                row["loads"] = _loads(q, option, duty, head, row, frame, top[2])
                if row["minimum_margin_mm"] <= 1e-6:
                    row["issue"] = "edge_uncertainty"
                    continue
                if any(c["issues"] for c in row["loads"]["cases"].values()):
                    row["issue"] = "load_or_contact_limit"
                    continue
                if q.feed_turn and q.feed_turn.turn_duty:
                    from .top_rotary_load import review_turn

                    pattern = q.patterns[row["pattern"]]
                    row["turn_load"] = review_turn(
                        q.feed_turn.turn_duty, duty, q.vacuum[option.name], row,
                        pitch_mm=pattern.pitch_mm, pivot_xy_mm=(-pattern.shift_x_mm, 0.),
                        position_error_mm=q.position_error_mm+row["maximum_play_mm"],
                        outer_radius_mm=option.max_lip_mm/2)
                    if any(c["issues"] for c in row["turn_load"]["cases"].values()):
                        row["issue"] = "rotary_load_or_contact_limit"
                        continue
                candidates.append((option, row))
        for row in batch:
            row.update(angle_deg=angle, plane_x_mm=top[2])
            for contact in row.get("contacts", []):
                contact["drive_mm"] = apply(invert_rigid(frame), contact["point_mm"])
        rows.extend(batch)
    if not candidates:
        return dict(result, status="no_test_layout")
    # Choose a geometry for the test drawing only. Do not rank unverified
    # vacuum ratings against a side grip or convert a test into a build job.
    option, row = max(candidates, key=lambda t: (t[1]["minimum_margin_mm"], t[1]["installation_margin_mm"]))
    trial = _trial(q, request, option, row, head, fixed, route, withdraw, export_step)
    result.update(status="review_required", trial=trial, trial_index=rows.index(row))
    return result
