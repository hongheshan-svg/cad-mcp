"""Transverse grid search on registered tube wall holes, before changing any CAD file."""
import math
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .assembly_change import Frame, RegisteredScene
from .drawing_delivery import Label
from .ir.common import Strict
from .ir.tube_stock import tangent_gap
from .slot_layout import Allowance, Length
from .tube_member import TubeMember


class InstalledTube(Strict):
    assembly: RegisteredScene
    member: Label
    world_from_tube: Frame = Field(description="由单管截面中心局部系到装配系，焊接件须另计实体在零件内的位姿")

    @model_validator(mode="after")
    def registration(self):
        if self.member not in self.assembly.members or len(self.assembly.members) < 2:
            raise ValueError("expected a registered tube with neighbors")
        return self


class LinkedEdge(Strict):
    name: Label
    basis: Label = Field(description="已核对的联动孔、直边或折弯切线位置及运动方向依据")
    gap_mm: Allowance = Field(description="原孔边到指定边界的名义净距")
    minimum_mm: Length
    loss_mm: Allowance
    increases_with: Literal["positive", "negative"] = Field(description="沿横向正或负方向移动时等量增加的净距")


class TubeShift(Strict):
    tube: TubeMember
    groups: list[Label] = Field(min_length=1, max_length=12, description="按同一来源重建的孔组名，沿共同横向同步平移")
    min_bend_mm: Length = Field(ge=.00001, description="孔边到圆角切线的最小净距")
    min_end_mm: Length = Field(ge=.00001, description="孔边到两端的最小净距")
    min_web_mm: Length = Field(ge=.00001, description="同壁孔边间最小净距")
    allowance_mm: Allowance = Field(description="单孔单侧最坏净距损失，孔间扣两份，另核实际偏差依据")
    pitch_mm: Length = Field(ge=.001, description="相对原位的横向移孔步距")
    max_steps: int = Field(strict=True, ge=1, le=1000, description="正负方向各自搜索步数")
    linked_edges: list[LinkedEdge] = Field(default_factory=list, max_length=32,
        description="联动孔到固定直边的额外约束，仅限垂直直边等量平移。不会代替装配中的实际移件")
    installed: InstalledTube | None = None

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("duplicate tube groups")
        if len({e.name for e in self.linked_edges}) != len(self.linked_edges):
            raise ValueError("duplicate linked edges")
        return self


def _axis(face):
    return "X" if face in ("front", "back") else "Y"


def search(part, request):
    selected = set(request.groups)
    holes = [(h, i) for h in part.holes for i in h.instances]
    axes = {_axis(h.face) for h, _ in holes if h.name in selected}
    if not selected <= {h.name for h, _ in holes} or len(axes) != 1:
        raise ValueError("select existing tube groups with a common transverse direction")
    if sum(h.name in selected for h, _ in holes) > 24:
        raise ValueError("at most 24 holes can move in a material replay")
    loss = request.allowance_mm
    limit = request.max_steps
    lo, hi = -limit, limit
    blocked = []
    lower, upper = [], []
    for h, i in holes:
        u, z = i.uv
        r = h.drill/2
        if min(z, part.thickness-z)-r < request.min_end_mm+loss-1e-9:
            blocked.append(dict(reason="end", group=h.name, index=i.index))
        if h.name in selected:
            half = tangent_gap(part.profile, h.face, 0, r)-request.min_bend_mm-loss
            lower.append((-half-u, f"{h.name}[{i.index}]"))
            upper.append((half-u, f"{h.name}[{i.index}]"))
        elif tangent_gap(part.profile, h.face, u, r) < request.min_bend_mm+loss-1e-9:
            blocked.append(dict(reason="fixed_bend", group=h.name, index=i.index))

    excluded = []
    for (h, i), (k, j) in combinations(holes, 2):
        pair = dict(groups=[h.name, k.name], indices=[i.index, j.index])
        moves = int(h.name in selected)-int(k.name in selected)
        if h.face != k.face:
            if moves and _axis(h.face) == _axis(k.face) and math.dist(i.uv, j.uv) < 1e-6:
                blocked.append(dict(reason="split_coaxial_pair", **pair))
            continue
        # A moving group must clear every stationary hole, even across rows.
        target = (h.drill+k.drill)/2+2*loss+request.min_web_mm
        if not moves:
            if math.dist(i.uv, j.uv) < target-1e-9:
                blocked.append(dict(reason="invariant_web", **pair))
            continue
        dz = abs(i.uv[1]-j.uv[1])
        if dz < target:
            center = (j.uv[0]-i.uv[0])*moves
            half = math.sqrt((target-dz)*(target+dz))
            excluded.append(dict(low_mm=center-half, high_mm=center+half, **pair))

    lo = max(lo, math.ceil((max(lower)[0]-1e-9)/request.pitch_mm))
    hi = min(hi, math.floor((min(upper)[0]+1e-9)/request.pitch_mm))
    if lo > hi:
        blocked.append(dict(reason="bend_or_travel_limit"))
    tube_limits = [lo, hi] if lo <= hi else None
    for edge in request.linked_edges:
        offset = edge.minimum_mm+edge.loss_mm-edge.gap_mm
        bound = math.ceil((offset-1e-9)/request.pitch_mm)
        if edge.increases_with == "positive":
            lower.append((offset, edge.name))
            lo = max(lo, bound)
        else:
            upper.append((-offset, edge.name))
            hi = min(hi, -bound)
    conflict = None
    if tube_limits and lo > hi:
        blocked.append(dict(reason="linked_edge_conflict", required_low_step=lo, required_high_step=hi))
        # Explain the inconsistency without issuing a trial or relaxing a limit.
        a, left = max(lower)
        b, right = min(upper)
        midpoint = (a+b)/2
        best = min(range(-limit, limit+1), key=lambda n: (abs(n*request.pitch_mm-midpoint), abs(n)))
        x = best*request.pitch_mm
        conflict = dict(lower_source=left, upper_source=right, lower_mm=a, upper_mm=b,
                        continuous_deficit_mm=max(0., a-b),
                        diagnostic_grid_shift_mm=x, worst_edge_shortfall_mm=max(a-x, x-b),
                        scope="moving_bends_and_linked_edges_only")
    allowed = []
    if not blocked:
        for step in range(lo, hi+1):
            shift = step*request.pitch_mm
            if not any(e["low_mm"]+1e-9 < shift < e["high_mm"]-1e-9 for e in excluded):
                allowed.append(step)
        if not allowed:
            blocked.append(dict(reason="neighbor_web"))
    runs = []
    for step in allowed:
        if not runs or step != runs[-1][1]+1:
            runs.append([step, step])
        else:
            runs[-1][1] = step
    chosen = min(allowed, key=lambda n: (abs(n), n)) if allowed else None
    shift = None if chosen is None else chosen*request.pitch_mm
    linked = [dict(name=e.name, basis=e.basis, initial_mm=e.gap_mm, required_nominal_mm=e.minimum_mm+e.loss_mm,
                   trial_mm=None if shift is None else e.gap_mm+(shift if e.increases_with == "positive" else -shift))
              for e in request.linked_edges]
    return dict(axis=next(iter(axes)), pitch_mm=request.pitch_mm, bend_step_bounds=tube_limits,
                permitted_step_ranges=runs, obstacles=excluded, linked_edges=linked, edge_conflict=conflict,
                blockers=blocked, shift_mm=shift)
