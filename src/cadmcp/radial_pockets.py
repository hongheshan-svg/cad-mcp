"""Pre-CAD screening for repeated, symmetric trapezoidal pockets in a uniform disc."""
import math
from decimal import Decimal
from typing import Annotated

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Nonnegative, Positive, Source
from .linear_chain import ChainDimension, Grade, LinearChain, LinearLimit, plan_linear_chain

Length = Annotated[float, Field(strict=True, ge=1e-5, le=1e6)]
Coordinate = Annotated[float, Field(strict=True, ge=-1e6, le=1e6)]


class Opening(Strict):
    name: Source
    center_mm: tuple[Coordinate, Coordinate]
    radius_mm: Length = Field(description="包含沉孔、螺纹及孔口倒角的最大投影半径")


class DiscEnvelope(Strict):
    usable_radius_mm: Length
    first_angle_deg: Coordinate = Field(description="首组中心线从盘心正 X 轴逆时针计角")
    min_wall_mm: Length
    wall_loss_mm: Nonnegative = Field(description="两侧边界向内偏移造成的合计壁厚损失")
    openings: list[Opening] = Field(max_length=2000)


class PocketSection(Strict):
    inner_mm: Length
    outer_mm: Length
    inner_width_mm: Length
    outer_width_mm: Length
    web_mm: Length
    rib_mm: Length | None = Field(default=None, description="填入时每组为中肋两侧对称的等宽双腔，宽度按单腔计")
    corner_radius_mm: float = Field(default=0, strict=True, ge=0, le=1e6,
                                    description="平面轮廓四角的等半径圆角，零为尖角，不含腔底过渡")

    @model_validator(mode="after")
    def ordered(self):
        if self.outer_mm <= self.inner_mm:
            raise ValueError("outer end must lie beyond inner end")
        if self.rib_mm is not None and self.inner_width_mm != self.outer_width_mm:
            raise ValueError("paired pockets require constant individual width")
        if self.corner_radius_mm:
            a, b, h, k = _inset(self)
            if b <= a or min(h, k) <= 0:
                raise ValueError("corner radius consumes a straight pocket edge")
        return self


class PocketLimits(Strict):
    grade_1804_2000: Grade | None = None
    plate: LinearLimit
    depth: LinearLimit
    web: LinearLimit
    gross_slope_kg_m2_per_mm: Positive | None = Field(
        default=None, description="候选盘体不含本组减重腔时的轴向惯量对板厚的斜率，须在整个范围内恒定")


class RadialPocketStudy(Strict):
    basis: Source
    plate_mm: Length
    density_kg_m3: Positive
    count: int = Field(strict=True, ge=1, le=512, description="均布的组数，每组一个单腔或两个对称腔")
    baseline: PocketSection
    options: list[PocketSection] = Field(min_length=1, max_length=256)
    min_extra_removed_kg_m2: Nonnegative
    max_radial_ratio: Positive
    max_transverse_ratio: Positive
    web_plus_mm: Nonnegative = Field(default=0, description="候选底厚正偏差，板厚及基线固定")
    web_minus_mm: Nonnegative = Field(default=0, description="候选底厚负偏差的绝对值，板厚及基线固定")
    limits: PocketLimits | None = None
    envelope: DiscEnvelope | None = None

    @model_validator(mode="after")
    def valid_sections(self):
        if self.envelope:
            holes = self.envelope.openings
            if len({h.name.strip().casefold() for h in holes}) != len(holes):
                raise ValueError("duplicate opening name")
            if self.count * len(holes) * len(self.options) > 500000:
                raise ValueError("split options to limit opening comparisons to 500000")
        if self.limits and (self.web_plus_mm or self.web_minus_mm):
            raise ValueError("do not combine a drawing chain with separate web allowances")
        if any(p.web_mm >= self.plate_mm for p in [self.baseline, *self.options]):
            raise ValueError("pockets must be blind and have positive depth")
        if any(p.web_mm <= self.web_minus_mm or p.web_mm+self.web_plus_mm >= self.plate_mm
               for p in self.options):
            raise ValueError("web variation must retain positive floor thickness and depth")
        return self


def _inset(p):
    """End coordinates and half widths of the trapezoid joining arc centers."""
    r = p.corner_radius_mm
    m = (p.outer_width_mm-p.inner_width_mm)/(2*(p.outer_mm-p.inner_mm))
    norm = math.hypot(1, m)
    return (p.inner_mm+r, p.outer_mm-r,
            p.inner_width_mm/2-r*(norm-m), p.outer_width_mm/2-r*(norm+m))


def _footprint(p):
    """Integrate area, polar second moment about the shaft, and finished perimeter."""
    a, b, h, k = _inset(p)
    length = b-a
    side = math.hypot(length, k-h)
    r = p.corner_radius_mm
    # Integrate x²+y² across the width, then integrate the cubic along the axis.
    def strip(x, w):
        return w*(x*x + w*w/12)

    polar = length/6 * (strip(a, 2*h) + 4*strip((a+b)/2, h+k) + strip(b, 2*k))
    perimeter = 2*(h+k+side)
    area = length*(h+k) + perimeter*r + math.pi*r*r
    if r:
        # Restore the four edge rectangles and four exterior circular sectors.
        nx, ny = (h-k)/side, length/side

        def rectangle(x, y, span):
            return r*span*(x*x + y*y + (span*span+r*r)/12)

        def sector(x, y, angle, integral_cos, integral_sin):
            return (angle*r*r*((x*x+y*y)/2 + r*r/4)
                    + 2*r**3/3*(x*integral_cos + y*integral_sin))

        angle = math.atan2(ny, nx)
        polar += math.fsum((
            rectangle(a-r/2, 0, 2*h), rectangle(b+r/2, 0, 2*k),
            2*rectangle((a+b+r*nx)/2, (h+k+r*ny)/2, side),
            2*sector(a, h, math.pi-angle, -ny, 1+nx),
            2*sector(b, k, angle, ny, 1-nx),
        ))
    return area, polar, perimeter + math.tau*r


def _clearances(p, study):
    env = study.envelope
    a, b, h, k = _inset(p)
    r = p.corner_radius_mm
    offset = (p.rib_mm+p.inner_width_mm)/2 if p.rib_mm else 0
    rim = env.usable_radius_mm - max(math.hypot(a, h+offset), math.hypot(b, k+offset)) - r
    walls = {"rim": rim}
    if p.rib_mm:
        walls["rib"] = p.rib_mm
    if study.count > 1:
        # Adjacent groups are mirror images across the sector bisector.
        half = math.pi/study.count
        walls["adjacent"] = 2*(min(x*math.sin(half)-(y+offset)*math.cos(half)
                                    for x, y in ((a, h), (b, k)))-r)
    nearest = None
    # The rounded outline is the inset polygon expanded by a disc of radius r.
    dx, dy = b-a, k-h
    for i in range(study.count):
        angle = math.radians(env.first_angle_deg) + math.tau*i/study.count
        c, s = math.cos(angle), math.sin(angle)
        for hole in env.openings:
            u, v = hole.center_mm
            x, y = c*u+s*v, abs(abs(c*v-s*u)-offset)
            t = max(0., min(1., ((x-a)*dx+(y-h)*dy)/(dx*dx+dy*dy)))
            dist = min(math.hypot(x-a, max(y-h, 0)), math.hypot(x-b, max(y-k, 0)),
                       math.hypot(x-a-t*dx, y-h-t*dy))
            if a <= x <= b and (y-h)*dx <= (x-a)*dy:
                dist = -dist
            gap = dist-r-hole.radius_mm
            if gap < walls.get("opening", math.inf):
                walls["opening"] = gap
                nearest = dict(group_index=i, opening=hole.name)
    return dict(nominal_mm=walls, nearest_opening=nearest,
                minimum_after_loss_mm=min(walls.values())-env.wall_loss_mm)


def _ideal(p, study):
    length = p.outer_mm - p.inner_mm
    width = max(p.inner_width_mm, p.outer_width_mm)
    depth = float(Decimal(str(study.plate_mm))-Decimal(str(p.web_mm)))
    area, polar, perimeter = _footprint(p)
    if p.rib_mm:
        offset = (width+p.rib_mm)/2
        polar = 2*(polar+area*offset**2)
        area *= 2
        perimeter *= 2
    # Equal pressure and material, simply supported strips. E * deflection / pressure in mm.
    factor = 5/(32*p.web_mm**3)
    return dict(depth_mm=depth, radial_mm=length, transverse_mm=width,
                pocket_count=study.count*(2 if p.rib_mm else 1),
                radial_normalized_mm=factor*length**4, transverse_normalized_mm=factor*width**4,
                floor_area_mm2=study.count*area, wall_perimeter_mm=study.count*perimeter,
                removed_mm3=study.count*depth*area,
                removed_kg_m2=study.count*depth*polar*study.density_kg_m3*1e-15)


def _chain(study, p, depth):
    limits = study.limits

    def dimension(name, nominal):
        return ChainDimension(name=name, nominal_mm=nominal, **getattr(limits, name).model_dump())

    return plan_linear_chain(LinearChain(
        basis=study.basis, grade_1804_2000=limits.grade_1804_2000,
        total=dimension("plate", study.plate_mm),
        segments=[dimension("depth", depth), dimension("web", p.web_mm)]))


def _worst_net(dimensions, plate, depth, extra, per_mm, gross):
    # At a fixed plate thickness the shallowest permitted cut retains the most
    # inertia. Its depth is piecewise linear with at most one interior break.
    low, high = dimensions["plate"]["feasible_mm"]
    min_depth = dimensions["depth"]["feasible_mm"][0]
    max_web = dimensions["web"]["feasible_mm"][1]
    choices = [low, high]
    if low < min_depth+max_web < high:
        choices.append(min_depth+max_web)

    def evaluate(t):
        d = max(min_depth, t-max_web)
        net = extra + (d-depth)*per_mm - (t-plate)*gross
        return dict(plate_mm=t, depth_mm=d, web_mm=t-d, net_reduction_kg_m2=net)

    return min(map(evaluate, choices), key=lambda x: x["net_reduction_kg_m2"])


def plan_radial_pockets(study: RadialPocketStudy) -> dict:
    base = _ideal(study.baseline, study)
    rows = []
    for i, p in enumerate(study.options):
        row = _ideal(p, study)
        extra = row["removed_kg_m2"] - base["removed_kg_m2"]
        per_mm = row["removed_kg_m2"]/row["depth_mm"]
        shallow = row["depth_mm"] - study.web_plus_mm
        thin = p.web_mm-study.web_minus_mm
        if study.limits:
            chain = _chain(study, p, row["depth_mm"])
            row["chain"] = chain
            if chain["reasons"]:
                row.update(index=i, section=p.model_dump(), reasons=chain["reasons"])
                rows.append(row)
                continue
            shallow = chain["dimensions"]["depth"]["feasible_mm"][0]
            thin = chain["dimensions"]["web"]["feasible_mm"][0]
        worst_extra = extra - (row["depth_mm"]-shallow)*per_mm
        thin_factor = (p.web_mm/thin)**3
        reasons = []
        if study.envelope:
            row["clearances"] = _clearances(p, study)
            if row["clearances"]["minimum_after_loss_mm"] < study.envelope.min_wall_mm:
                reasons.append("wall_clearance")
        for direction, limit in (("radial", study.max_radial_ratio),
                                 ("transverse", study.max_transverse_ratio)):
            key = direction + "_normalized_mm"
            ratio = row[key]/base[key]
            row[direction + "_ratio"] = ratio
            row[direction + "_worst_ratio"] = ratio*thin_factor
            if ratio*thin_factor > limit:
                reasons.append(direction + "_strip")
        if study.limits and study.limits.gross_slope_kg_m2_per_mm is not None:
            worst = _worst_net(chain["dimensions"], study.plate_mm, row["depth_mm"], extra, per_mm,
                               study.limits.gross_slope_kg_m2_per_mm)
            row["worst_net_case"] = worst
            if worst["net_reduction_kg_m2"] < study.min_extra_removed_kg_m2:
                reasons.append("net_inertia")
        elif worst_extra < study.min_extra_removed_kg_m2:
            reasons.append("removed_inertia")
        budget = (extra-study.min_extra_removed_kg_m2)/per_mm
        row.update(index=i, section=p.model_dump(), extra_removed_kg_m2=extra,
                   worst_extra_removed_kg_m2=worst_extra, depth_shortfall_budget_mm=budget, reasons=reasons)
        if not study.limits:
            row["web_plus_budget_mm"] = budget
        rows.append(row)
    best = min((r for r in rows if not r["reasons"]), key=lambda r: r["removed_mm3"], default=None)
    pending = ["actual_corner_radii_and_clearances", "native_mass_and_inertia",
               "plate_supports_and_loads", "strength_and_deformation", "machining_cost"]
    if any(p.rib_mm for p in [study.baseline, *study.options]):
        pending.append("rib_support_and_deflection")
    if study.limits:
        if study.limits.gross_slope_kg_m2_per_mm is None:
            pending.append("gross_plate_inertia_variation")
        if rows[0]["chain"]["all_dimensions_controlled"]:
            pending.append("confirm_closed_chain_controls")
    return dict(basis=study.basis, baseline=base, options=rows, trial=best["index"] if best else None,
                status="trial_only" if best else "no_candidate", production_release=False,
                pending=pending)
