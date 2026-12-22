"""Reconcile a four-screw smooth-envelope guide trial with one saved observation."""
from __future__ import annotations

import math

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.guide_retainer import GuideRetainer
from .learn.tripod import Coordinate, Distance
from .screw_readback import pilot_overlap
from .slot_layout import Allowance, _d
from .slot_readback import SlotObservation, SlotPartIdentity
from .socket_access import SocketAccess, SocketInputs, plan_socket_access
from .standards import METRIC
from .stepped_joint import _rigid_matrix


class GuideMount(Strict):
    assembly: Label
    x_mm: Distance
    y_mm: Distance
    tail_z_mm: Coordinate
    shoulder_z_mm: Distance
    retainer: GuideRetainer
    raised_head_mm: tuple[Coordinate, Coordinate, Coordinate] | None = Field(
        None, description="可选的抬起压头局部原点，底板底面坐标系，绕 X 翻转 180°")

    @model_validator(mode="after")
    def direct(self):
        r = self.retainer
        if (not r.screw or not 0 <= self.tail_z_mm < self.shoulder_z_mm
                or not 0 < r.screw.length_mm-self.shoulder_z_mm < r.strip_thickness_mm):
            raise ValueError("expected a through screw entering a tapped backing strip")
        return self


class GuideParts(Strict):
    plate: SlotPartIdentity
    sleeve: SlotPartIdentity
    strip: SlotPartIdentity
    screw: SlotPartIdentity
    head: SlotPartIdentity | None = None


class SideTransfer(Strict):
    """Assumed unobstructed horizontal sweep from the axis to a parked driver."""
    unscrew_mm: Distance = Field(description="工具带螺钉向上移动至分离工具前的行程")
    side_span_mm: tuple[Allowance, Distance] = Field(description="从初始头顶量起，沿横移全程保证无障碍的高度范围")
    side_radius_mm: Distance = Field(description="沿横移中心线全程含两端的最小自由半径")
    park_offset_mm: Distance = Field(description="工具轴横移至停放处的距离")
    pickup_radius_mm: Distance = Field(description="独立取件器运动包络半径，已含偏心")
    pickup_height_mm: Distance = Field(description="独立取件器超出螺钉头顶的最大高度")

    @model_validator(mode="after")
    def ordered(self):
        if self.side_span_mm[0] >= self.side_span_mm[1]:
            raise ValueError("side corridor must have positive height")
        return self


class GuideAccess(SocketInputs):
    clear_height_mm: Distance
    clear_radius_mm: Distance
    follow_mm: Distance = Field(description="螺钉总上升行程，含前段旋出")
    staged: SideTransfer | None = None


class RouteExport(Strict):
    """One independently recorded native-to-STEP export in the part's local frame."""
    native: str = Field(min_length=1, max_length=2048)
    native_sha256: Digest
    configuration: Label
    step: str = Field(min_length=1, max_length=2048)
    sha256: Digest


class GuideRoutes(Strict):
    driver: Label
    azimuths_deg: list[float] = Field(min_length=1, max_length=16,
                                      description="全局 XY 平面，自 +X 向 +Y 为正，范围 [0,360)")
    exports: list[RouteExport] = Field(min_length=4, max_length=5)

    @model_validator(mode="after")
    def distinct(self):
        if (len(set(self.azimuths_deg)) != len(self.azimuths_deg)
                or not all(0 <= a < 360 for a in self.azimuths_deg)):
            raise ValueError("expected distinct azimuths in [0,360)")
        if len({(e.native_sha256, e.configuration) for e in self.exports}) != len(self.exports):
            raise ValueError("duplicate native configuration in STEP exports")
        return self


class GuideScrewCheck(Strict):
    basis: Label
    mount: GuideMount
    parts: GuideParts
    observation: SlotObservation
    access: GuideAccess | None = None

    @model_validator(mode="after")
    def captured(self):
        snap = self.observation
        raised = self.mount.raised_head_mm is not None
        if raised != (self.parts.head is not None):
            raise ValueError("raised head pose and part identity must be supplied together")
        if (snap.name != self.mount.assembly or not snap.parts or snap.parts.keys() != snap.transforms_mm.keys()
                or len(snap.parts) != 11 + raised or snap.count != len(snap.hits)):
            raise ValueError("require the complete guide assembly capture including any planned head")
        if len({(i.sha256, i.configuration) for _, i in self.parts if i}) != 4 + raised:
            raise ValueError("ambiguous guide part identity")
        for matrix in snap.transforms_mm.values():
            _rigid_matrix(matrix)
        for h in snap.hits:
            if len(set(h.components)) != 2 or not set(h.components) <= snap.parts.keys():
                raise ValueError("unbound interference components")
        if self.access:
            s = self.mount.retainer.screw
            if (self.access.straight_end_mm > s.socket_depth_mm
                    or self.access.socket_flats_min_mm > s.socket_flats_mm):
                raise ValueError("access assumptions exceed the modelled hex socket")
        return self


def _transfer(mount, access, length, tool_radius, head_radius, issues):
    r, stage = mount.retainer, access.staged
    rise, lift = _d(stage.unscrew_mm), _d(access.follow_mm)
    depth = _d(r.screw.length_mm) - _d(mount.shoulder_z_mm)
    gap = _d(access.passage_gap_mm)
    lo, hi = map(_d, stage.side_span_mm)
    pickup = max(head_radius, _d(stage.pickup_radius_mm))
    # Deepest insertion gives the lowest tip. Shallowest gives the highest handle.
    separation = _d(access.withdrawal_mm) - _d(access.insertion_mm)
    tip = rise + separation - _d(access.depth_error_mm)
    handle = rise + separation + _d(access.depth_error_mm) + length
    removal = lift + _d(stage.pickup_height_mm)
    margins = {
        "thread_not_clear": rise - depth - _d(r.stack_error_mm),
        "driver_gap": tip - rise,
        "side_floor": tip - lo,
        "side_roof": hi - handle,
        "side_radius": _d(stage.side_radius_mm) - tool_radius,
        "parked_driver": _d(stage.park_offset_mm) - tool_radius - pickup,
    }
    issues.extend(k for k, margin in margins.items() if margin <= 0 or margin < gap)
    if rise >= lift:
        issues.append("no_pickup_travel")
    return max(handle, removal), max(tool_radius, pickup), dict(
        driver_span_mm=[float(tip), float(handle)], pickup_top_mm=float(removal),
        remaining_lift_mm=float(lift-rise), margins_mm={k: float(v) for k, v in margins.items()},
        handoff_verified=False)


def _access(mount, access):
    """One guaranteed free cylinder per site above the seated head, product absent."""
    req = SocketAccess(**access.model_dump(include=set(SocketInputs.model_fields)), layers=[], preassembly_excludes=[])
    rows = plan_socket_access(req)["candidates"]
    r = mount.retainer
    travel = _d(r.screw.length_mm)+_d(r.head_height_max_mm)+_d(r.stack_error_mm)
    head_radius = _d(r.head_diameters_mm[1])/2 + _d(r.radial_error_mm)
    height, width = _d(access.clear_height_mm), _d(access.clear_radius_mm)
    for row, driver in zip(rows, req.drivers, strict=True):
        length = _d(driver.straight_mm)+sum(_d(s.length_mm) for s in driver.tail)
        tool_radius = max([_d(driver.flats_max_mm)/_d(3).sqrt(), *(_d(t.diameter_max_mm)/2 for t in driver.tail)])
        tool_radius += _d(access.centering_mm)
        issues = list(row["installed"]["failures"])
        if access.staged:
            reach, radius, row["transfer"] = _transfer(mount, access, length, tool_radius, head_radius, issues)
        else:
            reach = (length - _d(access.insertion_mm) + _d(access.depth_error_mm)
                     + _d(access.follow_mm) + _d(access.withdrawal_mm))
            radius = max(tool_radius, head_radius)
        if _d(access.follow_mm) <= travel:
            issues.append("screw_not_clear")
        if reach >= height or access.staged and height-reach < _d(access.passage_gap_mm):
            issues.append("ceiling")
        if width <= radius or width-radius < _d(access.passage_gap_mm):
            issues.append("radial_space")
        row.update(rejected_by=issues, height_required_mm=float(reach), radius_required_mm=float(radius),
                   driver_radius_mm=float(tool_radius),
                   height_margin_mm=float(height-reach))
    return dict(drivers=rows, candidates=[v["code"] for v in rows if not v["rejected_by"]],
                basis=access.basis, surroundings_verified=False, service_authorized=False)


def check_guide_screws(request):
    mount, snap = request.mount, request.observation
    r = mount.retainer
    face = mount.shoulder_z_mm+r.head_height_max_mm
    depth = r.screw.length_mm-mount.shoulder_z_mm
    diameter = float(r.thread[1:])
    volume, mid = pilot_overlap(shank_mm=diameter, pilot_mm=METRIC[r.thread][0],
                                tip_diameter_mm=diameter, tip_chamfer_mm=0, depth_mm=depth)
    used, matched, rows = set(), set(), []

    def find(identity, x, y, z, flip=False):
        sign = -1 if flip else 1
        frame = ((1, 0, 0, x), (0, sign, 0, y), (0, 0, sign, z))
        candidates = [key for key, pose in snap.transforms_mm.items()
                      if key not in used and snap.parts[key] == identity and all(
                          abs(row[j]-expected[j]) <= (1e-6 if j == 3 else 1e-8)
                          for row, expected in zip(pose[:3], frame, strict=True) for j in range(4))]
        if len(candidates) != 1:
            raise ValueError(f"unresolved guide component at {(x, y, z)}")
        used.add(candidates[0])
        return candidates[0]

    plate = find(request.parts.plate, 0, 0, 0)
    head = find(request.parts.head, *mount.raised_head_mm, flip=True) if mount.raised_head_mm else None
    for x in (mount.x_mm, -mount.x_mm):
        strip = find(request.parts.strip, x, 0, -r.strip_thickness_mm)
        for y in (mount.y_mm, -mount.y_mm):
            sleeve = find(request.parts.sleeve, x, y, mount.tail_z_mm)
            screw = find(request.parts.screw, x, y, face, True)
            ids = [i for i, h in enumerate(snap.hits) if set(h.components) == {strip, screw}]
            center = (x, y, -mid)
            hit = snap.hits[ids[0]] if len(ids) == 1 else None
            match = bool(hit and hit.centroid_mm is not None and math.dist(hit.centroid_mm, center) <= 1e-5
                         and math.isclose(hit.volume_mm3, volume, rel_tol=1e-6, abs_tol=1e-7))
            if match:
                matched.add(ids[0])
            rows.append(dict(sleeve=sleeve, screw=screw, strip=strip, hit_indices=ids,
                             pilot_pattern=match, predicted_volume_mm3=volume, predicted_centroid_mm=center,
                             nominal_penetration_mm=depth))
    return dict(status="diagnostic_only", basis=request.basis, plate=plate, head=head, sites=rows,
                interference_count=snap.count, pilot_pattern_indices=sorted(matched),
                other_hit_indices=sorted(set(range(snap.count))-matched),
                unconfirmed_count=snap.unconfirmed_count,
                access=_access(mount, request.access) if request.access else None,
                thread_verified=False, retention_verified=False, production_release=False)
