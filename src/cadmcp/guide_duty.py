"""Two-carriage duty screen, for 50 km ball ratings with additive bidirectional load."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Coordinate
from .row_moment import Capacity, Point
from .selection import SelectionCosts
from .slot_layout import Allowance
from .twin_load import BoundedAccessory, MovingAccessory, RailMass, TwinCase, evaluate_loads


class SceneMass(Strict):
    basis: Label
    density_kg_m3: Capacity
    recorded_kg: Capacity | None = None


class BallRating(Strict):
    source: Label
    model: RailMass
    dynamic_50km_n: Capacity
    static_n: Capacity
    static_roll_nm: Capacity = Field(description="单滑块绕轨轴的静额定力矩，单位 N·m")
    costs_minor: SelectionCosts | None = None


class AxisState(Strict):
    offset_mm: Coordinate = Field(description="从注册位沿分轴正向的有符号位移")
    acceleration_m_s2: Coordinate = Field(description="相对主轴的有符号加速度")


class SecondaryAxis(Strict):
    basis: Label
    axis: Point = Field(description="主驱动坐标系中的平移单位向量")
    members: list[Label] = Field(min_length=1, max_length=144)
    states: dict[Label, AxisState] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def unit_axis(self):
        if abs(math.hypot(*self.axis)-1.) > 1e-8:
            raise ValueError("secondary translation requires a unit axis")
        return self


class GuideDuty(Strict):
    basis: Label
    omitted: list[Label] = Field(max_length=64)
    gravity_m_s2: Point
    members: dict[Label, SceneMass] = Field(min_length=2, max_length=64)
    accessories: list[MovingAccessory | BoundedAccessory] = Field(default_factory=list, max_length=64)
    cases: dict[Label, TwinCase] = Field(min_length=1, max_length=24)
    secondary_axes: dict[Label, SecondaryAxis] = Field(default_factory=dict, max_length=8)
    distance_mm: dict[Label, Allowance] = Field(description="每一工况在一个重复周期内的累计移动距离，静止或只查峰值填零")
    target_distance_km: Capacity
    static_factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False)
    load_factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False)
    capacity_factor: float = Field(strict=True, ge=1e-6, le=1, allow_inf_nan=False)
    ratings: dict[Label, BallRating] = Field(min_length=1, max_length=12)
    cost_basis: Label | None = None
    currency: str | None = Field(None, pattern="^[A-Z]{3}$")

    @model_validator(mode="after")
    def check(self):
        names = [*self.members, *(m.instance for m in self.accessories)]
        used = {k.casefold() for k in names}
        if len(used) != len(names) or sum(m.body_count for m in self.accessories
                                          if isinstance(m, MovingAccessory)) > 128:
            raise ValueError("duplicate moving unit or excessive accessory body count")
        for c in self.cases.values():
            ids = {k.casefold() for k in c.payload}
            if len(ids) != len(c.payload) or ids & used:
                raise ValueError("duplicate or already installed payload")
        if self.secondary_axes:
            known = set(names).union(*(c.payload for c in self.cases.values()))
            if len({k.casefold() for k in known}) != len(known):
                raise ValueError("ambiguous secondary payload spelling")
            assigned = set()
            for group in self.secondary_axes.values():
                if group.states.keys() != self.cases.keys():
                    raise ValueError("secondary states must cover every case exactly")
                for name in group.members:
                    if name not in known or name in assigned:
                        raise ValueError("unknown or duplicate secondary member")
                    assigned.add(name)
        if self.distance_mm.keys() != self.cases.keys() or not any(self.distance_mm.values()):
            raise ValueError("provide nonnegative distances for every case and a nonzero cycle")
        if any(r.costs_minor for r in self.ratings.values()) and not (self.currency and self.cost_basis):
            raise ValueError("cost evidence requires a common currency and cost basis")
        return self


def _shift(p, dz):
    return [p[0], p[1], p[2]-dz]


def reactions(q, rating, pitch, line, common, dz):
    # Change datum first. External force arms are specified at the case
    # pose, whereas member and payload centroids start at the registered pose.
    bodies = []
    for unit in common:
        if "center_vertices_mm" in unit:
            bodies.append(dict(unit, center_vertices_mm=[_shift(p, dz) for p in unit["center_vertices_mm"]]))
        else:
            bodies.append(dict(unit, center_mm=_shift(unit["center_mm"], dz)))
    cases = {}
    for name, case in q.cases.items():
        payload = {k: v.model_copy(update=dict(center_mm=_shift(v.center_mm, dz))) for k, v in case.payload.items()}
        cases[name] = case.model_copy(update=dict(application_mm=_shift(case.application_mm, dz), payload=payload))
    shifted = q.model_copy(update=dict(cases=cases))
    relative = {}
    for group in q.secondary_axes.values():
        for name, state in group.states.items():
            offset = tuple(v*state.offset_mm for v in group.axis)
            accel = tuple(v*state.acceleration_m_s2 for v in group.axis)
            relative.setdefault(name, {}).update(dict.fromkeys(group.members, (offset, accel)))
    for values in relative.values():
        for item in common:
            if item.get("follows") in values:
                values[item["instance"]] = values[item["follows"]]
    return evaluate_loads(shifted, rating.model, pitch, line, bodies, bidirectional=True, relative=relative)


def _side(q, rating, cases, side):
    forces = {k: c["bidirectional_n"][side] for k, c in cases.items()}
    worst = max(forces, key=forces.get)
    distance = math.fsum(q.distance_mm.values())
    # Upper envelope per segment. Different segments need not attain their
    # worst load at the same mass assignment.
    contributions = {k: v**3*q.distance_mm[k] for k, v in forces.items()}
    mean = math.cbrt(math.fsum(contributions.values())/distance)
    dynamic = q.load_factor*mean*math.cbrt(q.target_distance_km/50)/q.capacity_factor
    static = q.static_factor*forces[worst]
    return dict(peak_case=worst, peak_n=forces[worst], equivalent_n=mean,
                leading_distance_case=max(contributions, key=contributions.get) if mean else None,
                required_static_n=static, static_margin_n=rating.static_n-static,
                required_dynamic_50km_n=dynamic, dynamic_margin_n=rating.dynamic_50km_n-dynamic)


def check_duty(q, rating, pitch, line, common, dz):
    r = reactions(q, rating, pitch, line, common, dz)
    exceeded = list(r["component_limits_exceeded"])
    sides = {s: _side(q, rating, r["cases"], s) for s in ("minus", "plus")}
    for key, side in sides.items():
        for kind in ("static", "dynamic"):
            if side[kind+"_margin_n"] < 0:
                exceeded.append(key+"_"+kind)
    roll = r["peaks"]["pair_roll_nm"]
    demand = q.static_factor*roll["value"]
    if demand > rating.static_roll_nm:
        exceeded.append("single_block_roll_screen")
    return dict(block_shift_mm=dz, reactions=r, blocks=sides,
                roll=dict(peak_case=roll["case"], pair_nm=roll["value"], required_single_block_nm=demand,
                          margin_nm=rating.static_roll_nm-demand, distribution_verified=False),
                exceeded=exceeded, status="screen_exceeded" if exceeded else "hold",
                combined_rating_verified=False, service_life_verified=False, purchase_authorized=False)


def compare_duties(q, report, common, line, datum):
    centers = report["reference"]["centers_mm"]
    if len(centers) != 2:
        raise ValueError("guide duty requires two carriages on one rail")
    pitch = centers[1]-centers[0]
    for key, choice in report["choices"].items():
        rating = q.ratings[key]
        cost = rating.costs_minor
        missing = [k for k in SelectionCosts.model_fields if cost is None or getattr(cost, k) is None]
        total = None if missing else sum(getattr(cost, k).value for k in SelectionCosts.model_fields)
        results = {}
        if choice["hole_layout_candidate"]:
            for row in choice["rows"]:
                if not row["installation"]:
                    continue
                dz = row["block_shift_mm"]
                if dz not in results:
                    results[dz] = check_duty(q, rating, pitch, line, common, dz)
                row["duty_index"] = list(results).index(dz)
        choice["duty"] = dict(rating=rating.model_dump(mode="json"), positions=list(results.values()),
                              cost_missing=missing, total_cost_minor=total, cost_ranked=False,
                              status="not_run" if not results else "screen_exceeded" if
                              all(t["exceeded"] for t in results.values()) else "hold")
    report["duty"] = dict(basis=q.basis, omitted=q.omitted, datum_mm=datum, drive_xy_mm=line, members=common,
                          secondary_motion_verified=False, discrete_poses_only=True,
                          conditions=q.model_dump(mode="json", exclude={"members", "accessories", "ratings"}),
                          cycle_distance_mm=math.fsum(q.distance_mm.values()),
                          scope="two_ball_blocks_50km_additive_force_only_separate_static_roll",
                          preferred=None, motion_authorized=False, production_release=False)
