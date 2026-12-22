"""Synthesize a serial pick/transfer/return cycle and a guided pneumatic handling concept."""
from __future__ import annotations

import json
from fractions import Fraction
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .guided_axis import GuidedAxis, plan_guided_axis
from .pneumatic_candidates import Demand
from .pneumatic_screen import Positive, Source
from .station import ActionPlan, StationBrief, StationProposal, plan_station

_Length = Annotated[float, Field(ge=-1e9, le=1e9)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True,
                              allow_inf_nan=False, revalidate_instances="always")


class TransferPose(_Input):
    xyz_mm: list[_Length] = Field(min_length=3, max_length=3)
    yaw_deg: float | None = Field(default=None, ge=-360, le=360)


class AxisDatum(_Input):
    """Workpiece coordinate at the guide's zero displacement, in the request frame."""

    reference_mm: _Length
    basis: Source
    drive: GuidedAxis

    @model_validator(mode="after")
    def no_manual_offsets(self):
        if self.drive.required_offsets_mm is not None:
            raise ValueError("transfer computes required offsets from poses")
        return self


class TransferRequest(_Input):
    project: Source
    station: Source
    revision: Source
    configuration: Source
    basis: Source
    workpiece: Source
    workpiece_configuration: Source | None = None
    pickup: TransferPose
    delivery: TransferPose
    transit_z_mm: _Length | None = None
    traverse: AxisDatum | None = None
    lift: AxisDatum | None = None
    # n equivalent orientations per revolution. Never assume axial symmetry.
    yaw_symmetry_order: int = Field(default=1, ge=1, le=360)
    symmetry_basis: Source | None = None
    cycle_limit_s: Positive | None = None
    cycle_source: Source | None = None
    safe_stop: Source | None = None
    safe_stop_source: Source | None = None

    @model_validator(mode="after")
    def check_geometry(self):
        if self.yaw_symmetry_order > 1 and not self.symmetry_basis:
            raise ValueError("equivalent orientations need explicit evidence")
        if self.transit_z_mm is not None and self.transit_z_mm <= max(self.pickup.xyz_mm[2], self.delivery.xyz_mm[2]):
            raise ValueError("transit height must exceed both working heights")
        return self


class TransferItem(_Input):
    model: Source
    configuration: Source
    basis: Source
    part_no: Source | None = None


# This is one proposed family. A rail and its carriage are one purchasing unit.
# Only the identical opposing jaws are assumed to share a manufactured drawing.
_FAMILY = {
    "support": ("Foot", "Post", "Rib"),
    "traverse": ("Cross", "CrossSeat", "Limit", "Bolt", "CrossGuide", "Traverse", "TraverseJoint",
                 "TraverseValve1", "TraverseValve2"),
    "lift": ("Plate", "AirMount", "Stop", "BufferSeat", "Damper", "DamperTip", "LiftGuide",
             "Lift", "LiftJoint", "LiftValve1", "LiftValve2"),
    "grip": ("Seat", "Mount", "Finger", "Jaw1", "Jaw2", "Port1", "Port2"),
}
_MADE = {"Foot", "Post", "Rib", "Cross", "CrossSeat", "Limit", "Plate", "AirMount",
         "Stop", "BufferSeat", "Seat", "Mount", "Jaw"}
_DRIVES = {"Lift", "Traverse"}


def _slot(key):
    return key.rstrip("12")


def _yaw(request):
    a, b = request.pickup.yaw_deg, request.delivery.yaw_deg
    if a is None or b is None:
        return None
    period = Fraction(360, request.yaw_symmetry_order)
    turn = (Fraction(str(b))-Fraction(str(a))) % period
    return float(turn-period if turn > period/2 else turn)


def _axis_checks(req, index, pending):
    checks = {}
    for key, datum, i in (("Traverse", req.traverse, index), ("Lift", req.lift, 2)):
        if datum is None:
            pending.append("missing_axis_datum:" + key)
            continue
        if datum.drive.axis != "XYZ"[i]:
            raise ValueError(f"drive direction must use the transfer frame for {key}")
        coords = [req.pickup.xyz_mm[i], req.delivery.xyz_mm[i]]
        if i == 2:
            coords.append(req.transit_z_mm)
        drive = datum.drive.model_dump()
        if None not in coords:
            offsets = [float(Fraction(str(c))-Fraction(str(datum.reference_mm))) for c in coords]
            drive["required_offsets_mm"] = [min(offsets), max(offsets)]
        checks[key] = plan_guided_axis(drive)
        pending.extend(f"{key}:{issue}" for issue in checks[key]["issues"])
    return checks


def plan_transfer(request: TransferRequest | dict, catalog: dict[str, TransferItem] | None = None,
                  proposal: StationProposal | dict | None = None, baseline: StationBrief | dict | None = None) -> dict:
    """No input action or instance list. Distances are at the same workpiece datum throughout."""
    req = TransferRequest.model_validate(request)
    plan = StationProposal.model_validate(proposal if proposal is not None else {})
    if catalog is not None and not isinstance(catalog, dict):
        raise ValueError("expected a mapping from catalog roles to models")
    catalog = {key: TransferItem.model_validate(value) for key, value in (catalog or {}).items()}
    source, dest = req.pickup.xyz_mm, req.delivery.xyz_mm
    deltas = [Fraction(str(b))-Fraction(str(a)) for a, b in zip(source, dest)]
    axes = [i for i in (0, 1) if deltas[i]]
    if len(axes) != 1:
        raise ValueError("this family requires exactly one horizontal transfer axis (X or Y)")
    index, = axes
    height = req.transit_z_mm
    yaw = _yaw(req)
    pending = ["check_payload_and_grip", "check_swept_volume_and_access", "check_fasteners_and_services",
               "check_end_positions_and_stops"]
    if height is None:
        pending.append("transit_height_unknown")
    if source[2] != dest[2]:
        pending.append("two_position_lift_insufficient")
    if yaw is None:
        pending.append("orientation_unknown")
    elif yaw:
        pending.append("rotation_or_reorientation_required")
    checks = _axis_checks(req, index, pending)
    distances = {"Traverse": float(abs(deltas[index])),
                 "Lift": None if height is None else float(Fraction(str(height))-Fraction(str(min(source[2], dest[2]))))}
    # Preserve the actual geometry in the station baseline, including the high plane.
    # A changed lift height must invalidate the actions even if both endpoints are unchanged.
    steps = []
    current = [source[0], source[1], height]

    def action(key, objective, resource, target=None, rotation=None):
        nonlocal current
        end = current if target is None else target
        steps.append(dict(id=key, objective=objective, resources=[resource], source=req.basis,
                          after=[steps[-1]["id"]] if steps else [], start_mm=current, end_mm=end,
                          rotation_deg=rotation))
        current = end

    action("approach", "下降至取料位", "Lift", source)
    action("grip", "夹紧并确认工件", "Finger")
    action("raise", "带件升至横移高度", "Lift", [*source[:2], height])
    if yaw:
        action("orient", "调整工件方向", "Orient", rotation=yaw)
    action("carry", "带件横移", "Traverse", [*dest[:2], height])
    action("lower", "下降至交接位", "Lift", dest)
    action("release", "确认接收后松开", "Finger")
    action("withdraw", "空载升起", "Lift", [*dest[:2], height])
    if yaw:
        action("reset_orientation", "空载回转复位", "Orient", rotation=-yaw)
    action("return", "空载横移复位", "Traverse", [*source[:2], height])

    parts, tasks, modules = [], {}, {}
    slots = {_slot(key) for keys in _FAMILY.values() for key in keys} | {"Assembly"}
    if unknown := catalog.keys()-slots:
        raise ValueError(f"unknown catalog roles {sorted(unknown)}")
    for group, names in {**_FAMILY, "station": ("Assembly",)}.items():
        modules[group] = list(names)
        for name in names:
            slot = _slot(name)
            item = catalog.get(slot)
            kind = ("assembly" if slot == "Assembly" else "part" if slot in _MADE
                    else "cylinder" if slot in _DRIVES else "buy")
            if item is None:
                pending.append("unbound:" + name)
            if kind in ("part", "assembly"):
                tasks.setdefault(slot, []).append(name)
            parts.append(dict(occurrence=name, role=kind, **(item.model_dump() if item else
                              dict(model=f"pending:{slot}", configuration=req.configuration))))
    if yaw:
        modules["orientation"] = ["Orient"]
        parts.append(dict(occurrence="Orient", role="unresolved", model="pending:Orient",
                          configuration=req.configuration))
    if req.workpiece_configuration is None:
        pending.append("workpiece_configuration_unknown")
    parts.append(dict(occurrence="Sample", role="reference", model=req.workpiece,
                      configuration=req.workpiece_configuration or "pending:Sample", basis=req.basis))
    actions = []
    for step in steps:
        definition = {k: step[k] for k in ("id", "objective", "resources", "source", "after")}
        definition["objective"] += " " + json.dumps({k: step[k] for k in ("start_mm", "end_mm", "rotation_deg")})
        drive, = step["resources"]
        if drive in checks:
            definition["source"] += " " + getattr(req, drive.lower()).model_dump_json()
        actions.append(definition)
    brief = StationBrief(project=req.project, station=req.station, revision=req.revision,
                         configuration=req.configuration, scope_source=req.basis,
                         input_state=req.pickup.model_dump_json(),
                         output_state=json.dumps(dict(**req.delivery.model_dump(), symmetry=req.yaw_symmetry_order,
                                                      symmetry_basis=req.symmetry_basis), ensure_ascii=False),
                         safe_stop=req.safe_stop, safe_stop_source=req.safe_stop_source,
                         cycle_limit_s=req.cycle_limit_s, cycle_source=req.cycle_source, unresolved=pending,
                         components=parts, actions=actions)
    by_step = {p.action: p for p in plan.plans}
    if len(by_step) != len(plan.plans) or by_step.keys()-{s["id"] for s in steps}:
        raise ValueError("duplicate or unknown transfer action")
    # Never silently shorten the total stroke to the travel of one move.
    compiled = []
    for step in steps:
        key = step["id"]
        row = by_step.get(key, ActionPlan(action=key))
        drive, = step["resources"]
        if drive in distances:
            if len(row.demands) > 1 or any(d.occurrence != drive for d in row.demands):
                raise ValueError(f"unexpected drive demand for {key}")
            duty = row.demands[0] if row.demands else Demand(occurrence=drive)
            if duty.required_stroke_mm not in (None, distances[drive]):
                raise ValueError(f"stroke conflicts with transfer geometry for {key}")
            duty.required_stroke_mm = distances[drive]
            row.demands = [duty]
        compiled.append(row)
    plan.plans = compiled
    report = plan_station(brief, plan, baseline)
    return dict(status="hold", production_release=False, request=req.model_dump(mode="json"),
                axis="XY"[index], axis_checks=checks, delta_mm=list(map(float, deltas)), required_strokes_mm=distances,
                yaw_change_deg=yaw, steps=steps, modules=modules, intended_drawings=tasks,
                brief=brief.model_dump(mode="json"), proposal=plan.model_dump(mode="json"), review=report)
