"""Conservative shared stroke screening for a floating part between two compliant stops."""
from fractions import Fraction
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .drawing_scope import spec_digest
from .indexed_landing import LandingFixture
from .ir.common import Strict
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix


class Deflection(Strict):
    force_N: Allowance
    low_mm: Allowance
    high_mm: Allowance


class CompressionBand(Strict):
    basis: Label
    samples: list[Deflection] = Field(min_length=2, max_length=64)

    @model_validator(mode="after")
    def monotone(self):
        first = self.samples[0]
        if first.force_N or first.low_mm or first.high_mm:
            raise ValueError("start at free contact")
        for a, b in zip(self.samples, self.samples[1:]):
            if (a.force_N >= b.force_N or a.low_mm >= b.low_mm or
                    a.high_mm >= b.high_mm or b.low_mm > b.high_mm):
                raise ValueError("require strictly increasing compression envelopes")
        return self

    def at(self, load, edge):
        for a, b in zip(self.samples, self.samples[1:]):
            if a.force_N <= load <= b.force_N:
                ratio = (load-a.force_N)/(b.force_N-a.force_N)
                return getattr(a, edge)*(1-ratio)+getattr(b, edge)*ratio
        raise ValueError("no extrapolation outside measured compression data")


class SqueezeDuty(Strict):
    basis: Label
    front: CompressionBand
    rear: CompressionBand
    reaction_min_N: Length
    reaction_max_N: Length
    resistance_max_N: Allowance = Field(description="只阻碍前进的最大轴向阻力，含起动及保压状态")
    front_cap_N: Length = Field(description="受驱动能力和各件允许力共同限制的前端上限，卡住也适用")

    @model_validator(mode="after")
    def limits(self):
        if self.reaction_min_N > self.reaction_max_N:
            raise ValueError("reversed reaction limits")
        if (self.front_cap_N > self.front.samples[-1].force_N or
                self.reaction_max_N > self.rear.samples[-1].force_N):
            raise ValueError("compression evidence must cover force limits")
        return self


class PressVariant(Strict):
    basis: Label
    parts: dict[Label, LandingFixture] = Field(min_length=1, max_length=5)
    front_target: Label
    rear_target: Label
    supports: list[tuple[Label, Label]] = Field(default_factory=list, max_length=16,
                                               description="工件与固定导向支承的允许滑动接触对")
    duty: SqueezeDuty | None = None


class PusherChangeover(Strict):
    basis: Label
    toward: Literal["+X", "-X", "+Y", "-Y"]
    moving: dict[Label, LandingFixture] = Field(min_length=1, max_length=6)
    fixed: dict[Label, LandingFixture] = Field(min_length=1, max_length=12)
    front: Label
    rear: Label
    variants: dict[Label, PressVariant] = Field(min_length=1, max_length=8)
    stroke_mm: Length
    probe_mm: Length
    axial_budget_mm: Allowance | None = Field(None, description="每条最终轴向界限的总误差上界，含安装、产品和止动误差")
    clearance_mm: Length | None = Field(None, description="与其他零件首次接近前保留的轴向距离")
    increment_mm: Length | None = None
    curve_budget: int = Field(512, ge=1, le=4096, strict=True)
    export_contact: bool = False

    @model_validator(mode="after")
    def matches(self):
        if self.front not in self.moving or self.rear not in self.fixed or self.moving.keys() & self.fixed.keys():
            raise ValueError("register distinct front and rear stops")
        if not 1e-5 < self.probe_mm < self.stroke_mm:
            raise ValueError("probe outside measurement range")
        parts = [*self.moving.values(), *self.fixed.values()]
        for v in self.variants.values():
            if (v.front_target not in v.parts or v.rear_target not in v.parts or
                    v.parts.keys() & (self.moving.keys() | self.fixed.keys())):
                raise ValueError("unregistered target or reused fixture name")
            if any(a not in v.parts or b not in self.fixed or b == self.rear for a, b in v.supports):
                raise ValueError("invalid support contact")
            parts.extend(v.parts.values())
        for part in parts:
            _rigid_matrix(part.pose_mm)
        return self


def squeeze_bounds(d):
    """Front force = rear reaction + resistance R, 0 <= R <= Rmax.

    To attain the required reaction use the largest displacement at Rmax.
    For the upper limits use the least displacement at the reaction limit
    (R=0) and at the front force limit (R=Rmax), whichever is reached first.
    """
    low, high, r, cap = d.reaction_min_N, d.reaction_max_N, d.resistance_max_N, d.front_cap_N
    if low+r > cap:
        return None
    need = d.front.at(low+r, "high_mm")+d.rear.at(low, "high_mm")
    limits = {}
    if high <= cap:
        limits["rear_force"] = d.front.at(high, "low_mm")+d.rear.at(high, "low_mm")
    jam = d.front.at(cap, "low_mm")
    if cap-r <= high:
        limits["front_force"] = jam+d.rear.at(cap-r, "low_mm")
    return dict(need_mm=need, limits_mm=limits, jam_mm=jam,
                rear_motion_mm=d.rear.at(high, "high_mm"))


def setting(lower, upper, increment):
    lo, hi = max(lower.values()), min(upper.values())
    data = dict(lower_mm=lo, upper_mm=hi, lower_bounds_mm=lower, upper_bounds_mm=upper,
                deficit_mm=max(0., lo-hi), trial_mm=None)
    if lo > hi:
        return dict(data, status="disjoint")
    a, b, step = (Fraction(str(x)) for x in (lo, hi, increment))
    first, last = -(-a//step), b//step
    if first > last:
        return dict(data, status="no_setting")
    # Nearest available tick to the centre maximises the least axial margin.
    tick = min(last, max(first, round((a+b)/(2*step))))
    return dict(data, status="trial_only", trial_mm=float(tick*step),
                margin_mm=float(min(tick*step-a, b-tick*step)), ticks=[first, last])


def contact_specs(q, key, scene):
    """Build two review steps from the measured, pre-contact station frame."""
    from pathlib import PureWindowsPath

    from .ir import AssemblySpec, DrawingSpec
    from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate

    v = q.variants[key]
    axis = tuple((1 if q.toward[0] == "+" else -1) if c == q.toward[1] else 0 for c in "XYZ")
    components, members, names, files = [], {}, {}, {}
    for parts, dx in ((q.fixed, 0.), (v.parts, scene["product_offset_mm"]), (q.moving, scene["stroke_mm"])):
        move = translate(*(d*dx for d in axis))
        for label, part in parts.items():
            src = part.source
            file = PureWindowsPath(src.native).name
            identity = dict(sha256=src.native_sha256, configuration=src.configuration)
            binding = (file, identity, src.sha256)
            if not file or names.setdefault(file.casefold(), binding) != binding:
                return dict(status="ambiguous_workspace_file", member=label, steps=[])
            files.setdefault("file:"+file, dict(file=src.step, sha256=src.sha256))
            placement = matmul(move, part.pose_mm)
            orientation = euler_xyz(placement)
            offset = [r[3] for r in placement[:3]]
            if not same_frame(placement, matmul(translate(*offset), rotate_xyz(*orientation))):
                return dict(status="unresolved_rotation", member=label, steps=[])
            name = f"Item{len(components)+1:02d}"
            members[name] = dict(member=label, step_sha256=src.sha256)
            components.append(dict(id=name, source="file:"+file, expected_native=identity,
                                   place=dict(mode="fixed", offset=offset, rotate=orientation)))
    # STEP headers contain export timestamps. Re-running the same trial must
    # identify the same native job, even when its exported file bytes differ.
    revision = spec_digest(dict(variant=key, components=components, members=members))[:16]
    assembly = AssemblySpec(name="PressTrial"+revision, part_no="TEST-"+revision, title="换型压头试装",
                            components=components, properties=dict(Designer="AI", ReviewStatus="试装待核，禁止投产"))
    drawing = DrawingSpec(model=assembly.name, dimensions="none", sections="none",
                          views=[dict(type=k) for k in ("front", "top", "left")],
                          title_block=dict(designer="AI", revision="T1"),
                          notes=[f"换型试装 {key}，禁止采购及投产。",
                                 "双端初触前的自由态，按保存位置固定装配。",
                                 "工件卡住、限位和压紧力待核。"])
    return dict(status="review_only", members=members, native_verified=False,
                steps=[dict(spec=assembly.model_dump(mode="json", exclude_none=True), workspace_steps=files),
                       dict(spec=drawing.model_dump(mode="json", exclude_none=True), expect=dict(pdf_pages=1))])


def compare_strokes(q, rows):
    missing = [k for k in ("axial_budget_mm", "clearance_mm", "increment_mm") if getattr(q, k) is None]
    low, high = {}, {}
    for key, v in q.variants.items():
        row = rows[key]
        if v.duty is None:
            missing.append(key+"/duty")
        if v.duty is None or row["issues"] or q.increment_mm is None:
            continue
        if q.axial_budget_mm is None or q.clearance_mm is None:
            continue
        demand = row["squeeze"]
        error = q.axial_budget_mm
        lower = dict(reaction=row["double_contact_mm"][1]+demand["need_mm"]+error)
        upper = {k: row["double_contact_mm"][0]+x-error for k, x in demand["limits_mm"].items()}
        upper.update(jam=row["front_contact"]["lower_mm"]+demand["jam_mm"]-error,
                     travel=q.stroke_mm-error, obstacle=row["path_bound_mm"]-error-q.clearance_mm)
        row["window"] = setting(lower, upper, q.increment_mm)
        low[key], high[key] = max(lower.values()), min(upper.values())
    if missing or len(low) != len(rows):
        return dict(status="incomplete" if missing else "hold", missing=missing, trial_mm=None)
    return setting(low, high, q.increment_mm)
