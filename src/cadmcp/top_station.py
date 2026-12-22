"""Keep proxy geometry, proposed feed changes and actuator limits separate from native evidence."""
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.assembly_resolve import apply, translate, matmul
from .ir.common import Strict
from .jaw_motion import review_axes
from .jaw_pickup import Pose
from .jaw_route import Offset
from .learn.step_pair import _mounted, _require_solid
from .stepped_joint import _rigid_matrix


class FeedProxy(Strict):
    basis: Label = Field(description="单实体试算件来源、几何简化和缺项，不作为原生导出")
    file: str = Field(min_length=1, max_length=2048)
    sha256: Digest
    drive_from_proxy_mm: Pose

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.drive_from_proxy_mm)
        return self


Angle = Annotated[float, Field(strict=True, ge=-360., le=360., allow_inf_nan=False)]


class FeedChange(Strict):
    basis: Label = Field(description="另试改变供料姿态与位置的依据，必须重新验证上游供料和方向")
    align_to_seat: bool = Field(strict=True, description="在登记供料基准点改用落座方向，另试无需回转的直送")
    shift_mm: Offset = Field(description="改变方向后，沿气爪坐标平移工艺基准点")
    proxy_shifts_mm: dict[Label, Offset] = Field(default_factory=dict, max_length=8,
        description="改型试算件独立平移量，气爪坐标。另核安装和功能")


class FeedStation(Strict):
    basis: Label
    proxies: dict[Label, FeedProxy] = Field(default_factory=dict, max_length=8)
    turn_limits_deg: tuple[Angle, Angle] | None = Field(None,
        description="供料端起转的有符号角度范围，[0,0] 表示按无回转轴试算。缺失则未知")
    change: FeedChange | None = None

    @model_validator(mode="after")
    def range_contains_origin(self):
        if self.turn_limits_deg and not self.turn_limits_deg[0] <= 0 <= self.turn_limits_deg[1]:
            raise ValueError("turn limits must include zero")
        if self.change and not self.change.proxy_shifts_mm.keys() <= self.proxies.keys():
            raise ValueError("only registered trial fixtures may move in a redesign")
        return self


def proxy_scene(station, fixed, load):
    scene = dict(fixed)
    for key, proxy in station.proxies.items():
        name = "proxy:"+key
        if not load or name in scene:
            raise ValueError("require distinct proxy names and a trial STEP loader")
        scene[name] = _mounted(_require_solid(load(proxy)), proxy.drive_from_proxy_mm[:3])
    return scene


def changed_target(change, destination, initial):
    target = destination.drive_from_product_mm
    orientation = initial if change.align_to_seat else target
    datum = destination.datum_mm
    shift = [a-b+delta for a, b, delta in zip(apply(target, datum), apply(orientation, datum),
                                               change.shift_mm, strict=True)]
    return matmul(translate(*shift), orientation)


def limits(station, mechanism, feed_delta, level, stop, turn):
    # The stage reference is the registered seated plate centre. Its offset
    # at the feed differs from the product datum offset on eccentric heads.
    x, y, z = feed_delta
    points = [(x, y, z), (level, y, z), (level, 0., 0.), (stop, 0., 0.)]
    linear = review_axes(mechanism, points) if mechanism else None
    issues, missing = [], []
    if linear is None:
        missing.append("linear_axes")
    else:
        issues.extend(linear["issues"])
        missing.extend(linear["missing"])
        if mechanism.members:
            missing.append("new_head_follower_geometry")
    if turn:
        angles = station.turn_limits_deg
        if angles is None:
            missing.append("turn_limits")
        elif not angles[0] <= turn <= angles[1]:
            issues.append("turn_out_of_range")
    return dict(status="blocked" if issues else "unresolved" if missing else "within_declared_limits",
                points_mm=points, rotation_deg=turn, linear=linear, issues=issues, missing=missing,
                motion_authorized=False)


def extraction(product, scene, station, rise):
    """Reverse the relative motion so a flat guide can be checked by precise prisms."""
    from .learn.contact_sweep import contact_sweep

    cases = {}
    for key in station.proxies:
        try:
            cases[key] = contact_sweep(scene["proxy:"+key], product, (-rise, 0., 0.))
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            cases[key] = dict(status="unresolved", reason=str(exc))
    states = {v["status"] for v in cases.values()}
    return dict(status="overlap" if "overlap" in states else "unresolved" if "unresolved" in states
                else "no_nominal_overlap", cases=cases, maximum_rise_mm=rise,
                clearance_verified=False, support_verified=False)
