"""Straight tool strokes, installed heads and the order in which they may be fitted."""
from graphlib import CycleError, TopologicalSorter
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import _Loss, _Size


class PlateHead(Strict):
    radius_mm: _Size = Field(description="从固定轴到紧固件头及垫圈最外侧的包络半径上限")
    height_mm: _Size = Field(description="从板外表面向外的叠高上限")


class DriverBand(Strict):
    end_mm: _Size = Field(description="工具就位时本段外端离板外表面的距离，从上一段终点接续")
    radius_mm: _Size = Field(description="含旋转、摆动和跳动的最大包络半径")


class DriverStroke(Strict):
    start_mm: _Loss = Field(description="就位时工具最靠板处到板外表面的距离")
    bands: list[DriverBand] = Field(min_length=1, max_length=12)
    withdrawal_mm: _Size = Field(description="沿固定轴从就位位置到脱离操作区的直退行程")

    @model_validator(mode="after")
    def increasing(self):
        start = self.start_mm
        for band in self.bands:
            if band.end_mm <= start:
                raise ValueError("driver bands must have increasing axial ends")
            start = band.end_mm
        return self

    def sweep(self, offset):
        # Union over all intermediate positions, including a large collar
        # travelling through the narrower section ahead of it.
        start = self.start_mm
        for band in self.bands:
            yield start, band.end_mm+self.withdrawal_mm, band.radius_mm+offset
            start = band.end_mm


class PlateKit(Strict):
    code: Label
    basis: Label = Field(description="工具选用、轮廓上限、驱动接口与退刀行程依据")
    drivers: dict[Label, DriverStroke]


class PlateAccess(Strict):
    basis: Label
    heads: dict[Label, PlateHead]
    kits: list[PlateKit] = Field(min_length=1, max_length=16)
    later_members: list[Label] = Field(default_factory=list, max_length=24,
                                       description="明确在本次紧固后才合装的邻件，禁止移走支座")
    require_in_place: bool = Field(default=True, description="每个位置均须在全装状态下可独立操作")
    resolution_mm: _Size = Field(default=.05, ge=.005, le=1, description="基准等径圆柱可用长度的区间精度")

    @model_validator(mode="after")
    def coverage(self):
        if len({k.code for k in self.kits}) != len(self.kits):
            raise ValueError("duplicate kit")
        if len(set(self.later_members)) != len(self.later_members):
            raise ValueError("duplicate later member")
        if any(set(k.drivers) != set(self.heads) for k in self.kits):
            raise ValueError("every kit must cover all head groups")
        return self

    def validate_scene(self, request, installation):
        if set(self.heads) != {t.group for t in request.tracks}:
            raise ValueError("every guided group requires one head envelope")
        optional = {m.name for m in installation.members if m.minimum_support_mm2 is None}
        if not set(self.later_members) <= optional:
            raise ValueError("only registered non-support members may be fitted later")
        work = 0
        for t in request.tracks:
            head = self.heads[t.group]
            if head.radius_mm*2 < t.rod_max_mm:
                raise ValueError("head envelope narrower than the rod")
            for kit in self.kits:
                tool = kit.drivers[t.group]
                if tool.start_mm > head.height_mm:
                    raise ValueError("driver stops short of the fastener")
                work += len(tool.bands)*len(t.rod_centers_mm)
        if work*len(installation.members) > 8192:
            raise ValueError("split the kits into smaller batches")


def tool_axes(request, access):
    for t in request.tracks:
        offset = math.hypot(*t.rod_position_mm)
        head = access.heads[t.group]
        for index, xy in enumerate(t.rod_centers_mm):
            yield dict(group=t.group, index=index, center_mm=xy, offset_mm=offset,
                       head_radius_mm=head.radius_mm+offset, head_height_mm=head.height_mm)


def head_conflicts(axes, gap):
    return [(i, j) for i, a in enumerate(axes) for j, b in enumerate(axes[:i])
            if math.dist(a["center_mm"], b["center_mm"]) <= a["head_radius_mm"]+b["head_radius_mm"]+gap+1e-6]


def fit_order(axes, strokes, gap):
    """A tool hitting B's installed head while driving A requires A before B."""
    graph = {i: set() for i in range(len(axes))}
    for i, a in enumerate(axes):
        for j, b in enumerate(axes):
            if i == j:
                continue
            distance = math.dist(a["center_mm"], b["center_mm"])
            for start, _, radius in strokes[i]:
                radial = max(0., distance-radius-b["head_radius_mm"])
                axial = max(0., start-b["head_height_mm"])
                if math.hypot(radial, axial) <= gap+1e-6:
                    graph[j].add(i)
                    break
    edges = [(i, j) for j, prior in graph.items() for i in sorted(prior)]
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        return dict(before=edges, cycle=exc.args[1], order=[])
    return dict(before=edges, cycle=[], order=order)
