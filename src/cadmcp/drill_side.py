"""Frictionless 2+1 edge location of a directly supported rectangular plate."""
from itertools import product
from math import hypot

from pydantic import Field, model_validator

from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class SideLoads(Strict):
    force_abs_n: tuple[Allowance, Allowance] = Field(description="孔轴处 X、Y 切削力绝对上界，独立双向")
    torque_abs_nmm: Allowance = Field(description="绕孔轴的扭矩绝对上界，含反转")
    max_depth_mm: Allowance = Field(description="横向力作用点在进刀面至该深度之间")


class EdgeLayout(Strict):
    stops_x_mm: tuple[Position, Position] = Field(description="负 Y 边两挡点的 X，按递增顺序")
    end_y_mm: Position = Field(description="负 X 边端挡的 Y")
    push_x_y_mm: Position = Field(description="正 X 边推紧点的 Y")
    push_y_x_mm: Position = Field(description="正 Y 边推紧点的 X")
    push_x_n: tuple[Length, Length]
    push_y_n: tuple[Length, Length]
    depth_mm: Length = Field(description="五点中心离进刀面的深度")
    size_mm: Length = Field(description="五个相同的立方接触量规边长")
    error_mm: Allowance = Field(description="各接触合力沿边及高度方向的独立位置误差上界，含安装和偏载")
    area_min_mm2: Length
    mean_limit_mpa: Length
    capacity_n: Length

    @model_validator(mode="after")
    def check_layout(self):
        if any(a > b for a, b in (self.push_x_n, self.push_y_n)):
            raise ValueError("unordered side preload interval")
        if self.area_min_mm2 > self.size_mm**2:
            raise ValueError("effective area exceeds square face")
        return self

    def offsets(self, box):
        r = self.size_mm/2
        z = box.zmax-self.depth_mm-r
        a, b = self.stops_x_mm
        return dict(StopA=[a, box.ymin-r, z], StopB=[b, box.ymin-r, z],
                    StopX=[box.xmin-r, self.end_y_mm, z],
                    PushX=[box.xmax+r, self.push_x_y_mm, z], PushY=[self.push_y_x_mm, box.ymax+r, z])


def side_land(model, request, setup, holes):
    side = setup.contacts.edges
    reserve = request.loads.edge_reserve_mm
    b = model.bbox
    half = side.size_mm/2
    r = half+side.error_mm
    margin = min(side.depth_mm, request.limits.stock_mm[0]-side.depth_mm)-r-reserve
    a, c = side.stops_x_mm
    margin = min(margin, c-a-2*r)
    if margin <= 0:
        return margin
    positions = side.offsets(b)
    if set(positions) & (setup.contacts.pads.keys() | setup.contacts.clamps.keys()):
        raise ValueError("distinct side and vertical contact names required")
    for name, (x, y, _) in positions.items():
        # Project all holes onto the side contact strip, even blind holes.
        along_x = name not in ("PushX", "StopX")
        t, lo, hi, edge = ((x, b.xmin, b.xmax, b.ymin if name.startswith("Stop") else b.ymax)
                           if along_x else (y, b.ymin, b.ymax, b.xmin if name == "StopX" else b.xmax))
        margin = min(margin, t-lo-r-reserve, hi-t-r-reserve)
        for (u, v), radius in holes:
            p, q = (u, v) if along_x else (v, u)
            margin = min(margin, hypot(max(0, abs(p-t)-r), q-edge)-radius-reserve)
        dx, dy = (r, half) if along_x else (half, r)
        bound = setup.bounds.get(name)
        if (not bound or bound.top_mm < r-side.depth_mm or
                any(i-d < low or i+d > high for i, d, low, high in
                    zip((x, y), (dx, dy), bound.low_mm, bound.high_mm))):
            raise ValueError("fixture envelope must cover side contact: "+name)
        for key, other in setup.bounds.items():
            if key != name and other.top_mm >= -side.depth_mm-r:
                margin = min(margin, max(other.low_mm[0]-x-dx, x-dx-other.high_mm[0],
                                         other.low_mm[1]-y-dy, y-dy-other.high_mm[1]))
    return margin


def _extremes(points, side, cut, radial):
    # Moment balance about the opposing Y stop gives each Y reaction directly.
    # The lever denominator stays positive. For fixed forces the quotient is
    # linear-fractional in each stop coordinate, hence corners suffice.
    e = side.error_mm
    left, right = side.stops_x_mm
    fx, fy = cut.force_abs_n
    for name, sign, other in (("StopA", -1, right), ("StopB", 1, left)):
        for da, db, dz in product((-e, e) if e else (0.,), repeat=3):
            pivot = other+(db if sign < 0 else da)
            arm = sign*((right+db)-(left+da))
            end = side.end_y_mm+dz
            # Allow both cutting directions independently. The radial position
            # disk contributes its support function in the moment direction.
            peak, index = max((abs(y-end)*fx+abs(pivot-x)*fy, i)
                              for i, (x, y) in enumerate(points, 1))
            peak += cut.torque_abs_nmm + radial*hypot(fx, fy)
            for px, py in product(side.push_x_n, side.push_y_n):
                m = (end-side.push_x_y_mm)*px+(side.push_y_x_mm-pivot)*py
                spread = peak+e*(px+py)
                yield name, (m-spread)/arm, index, abs(arm)
                yield name, (m+spread)/arm, index, abs(arm)


def screen_edges(model, points, request, setup, holes):
    cut, side = request.loads.side, setup.contacts.edges
    margin = side_land(model, request, setup, holes)
    result = dict(land_margin_mm=margin, production_release=False)
    if margin <= 0:
        return dict(result, status="edge_contact_conflict")
    fx, fy = cut.force_abs_n
    values = dict(StopX=[(side.push_x_n[0]-fx, None), (side.push_x_n[1]+fx, None)],
                  StopA=[], StopB=[], PushX=[(f, None) for f in side.push_x_n],
                  PushY=[(f, None) for f in side.push_y_n])
    limit = min(side.capacity_n, side.area_min_mm2*side.mean_limit_mpa)
    minimum = request.loads.minimum_reaction_n
    # One additional N mm of either torque sign changes each stop reaction
    # by 1/span N. Keep its own span with every corner, not the nominal span.
    margins = []
    for name, value, index, span in _extremes(points, side, cut, request.radial_error_mm):
        values[name].append((value, index))
        margins.extend([((value-minimum)*span, name, index, "minimum_reaction"),
                        ((limit-value)*span, name, index, "capacity")])
    margin, stop, hole, reason = min(margins)
    result["stop_torque_margin"] = dict(additional_abs_nmm=margin, stop=stop, hole=hole, constraint=reason)
    reactions, failures = {}, {}
    for name, rows in values.items():
        (lo, i), (hi, j) = min(rows), max(rows)
        reactions[name] = dict(minimum_n=lo, maximum_n=hi, minimum_hole=i, maximum_hole=j,
                               mean_max_mpa=max(0., hi)/side.area_min_mm2)
        reasons = []
        if lo < minimum:
            reasons.append("insufficient_contact")
        if hi > limit:
            reasons.append("capacity_exceeded")
        if reasons:
            failures[name] = reasons
    result.update(reactions=reactions, failures=failures, limit_n=limit, minimum_required_n=minimum)
    if failures:
        return dict(result, status="side_force_conflict")
    # About the nominal horizontal plane of the side forces, account for
    # unequal contact heights. Use equilibrium to bound sums of positive
    # reactions without adding maxima from mutually exclusive cases.
    lever = max(side.depth_mm, cut.max_depth_mm-side.depth_mm)

    def tilt(force, push):
        return lever*force + side.error_mm*(2*push[1]+force)

    return dict(result, status="side_screen_passed",
                added_moment_abs_nmm=[tilt(fy, side.push_y_n), tilt(fx, side.push_x_n)])
