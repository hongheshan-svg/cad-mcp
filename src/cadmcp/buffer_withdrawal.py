"""Screen empty, upright lift-outs followed by single-lane transfers to a common exit."""
from fractions import Fraction
from pathlib import PureWindowsPath
import math
from typing import Annotated

from pydantic import Field, StrictInt

from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec
from .ir.common import Strict
from .learn.tripod import Distance
from .product_family import Allowance
from .row_traverse import _move


_Coord = Annotated[float, Field(strict=True, ge=-100_000, le=100_000, allow_inf_nan=False)]


class KeepOut(Strict):
    x_mm: _Coord
    y_mm: _Coord
    radius_mm: Distance = Field(description="完整工作高度内的禁入柱半径，含障碍物位置误差")


class TransferAxis(Strict):
    speed_mm_s: Distance
    acceleration_mm_s2: float = Field(strict=True, gt=0, le=1e7, allow_inf_nan=False)
    settle_ms: StrictInt = Field(ge=0, le=86_400_000)
    available_mm: Distance = Field(description="已扣两端保留量和定位偏差的可用行程")


class RackWithdrawal(Strict):
    basis: Label = Field(description="空筒直立取出并移至共同交接点。给出定心、夹具、包络、工作区、行程和运动参数依据")
    assembly_no: Label
    exit_x_mm: _Coord = Field(description="交接中心在 X 轴上，必须越过底板端部，终点不下降")
    workspace_mm: tuple[_Coord, _Coord, _Coord, _Coord] = Field(description="可用平面范围 xmin,xmax,ymin,ymax")
    obstacles: dict[Label, KeepOut] = Field(max_length=32)
    lane_pitch_mm: Distance
    lane_steps: StrictInt = Field(ge=1, le=256)
    gap_mm: Distance = Field(description="横移阶段最小净距，含对台面、上方、邻筒及禁入柱的附加要求")
    pickup_error_mm: Allowance | None = Field(default=None, description="起吊前确认的筒轴相对理论筒位最大径向偏差，缺失时不假设自动居中")
    tracking_mm: Allowance = Field(description="除定心误差外，整个路径的额外径向跟随误差上界")
    lift_error_mm: Allowance
    horizontal: TransferAxis = Field(description="X、Y 使用同一组运动参数，行程上限按两轴较小值")
    vertical: TransferAxis
    moving_limit_ms: StrictInt = Field(gt=0, le=86_400_000, description="单只单程纯移动与逐段稳定时间上限，不含夹放和返程")


def _q(value):
    return Fraction(str(value))


def _separation(x, y, start, end, radius, gap):
    """Exact point to closed axial segment. Include projections inside the leg."""
    a, b = start, end
    if a[0] != b[0] and a[1] != b[1]:
        raise ValueError("expected axis-aligned travel")
    cx, cy = (max(min(i, j), min(v, max(i, j))) for v, i, j in zip((x, y), a, b, strict=True))
    squared = (cx-x)**2+(cy-y)**2
    # Keep decisions exact. Report a lower bound on distance to the nearest micron.
    lower = Fraction(math.isqrt(math.floor(squared*1_000_000)), 1000)-radius
    return squared >= (radius+gap)**2, lower, (cx, cy)


def _timing(axis, travel):
    profile, duration = _move(travel, _q(axis.speed_mm_s), _q(axis.acceleration_mm_s2))
    return dict(profile=profile, distance_mm=float(travel), move_ms=duration, settle_ms=axis.settle_ms)


def _path(x, lane, request, radius, obstacles, lift, start_z, timing):
    exit_x = _q(request.exit_x_mm)
    gap = _q(request.gap_mm)
    left, right, bottom, top = map(_q, request.workspace_mm)
    points = [(x, 0), (exit_x, 0)] if not lane else [(x, 0), (x, lane), (exit_x, lane), (exit_x, 0)]
    issues, legs = [], []
    if abs(lane) > _q(request.horizontal.available_mm):
        issues.append("y_stroke")
    if abs(exit_x-x) > _q(request.horizontal.available_mm):
        issues.append("x_stroke")
    if lift > _q(request.vertical.available_mm):
        issues.append("z_stroke")
    space = min(min(px-left, right-px, py-bottom, top-py) for px, py in points)-radius
    if space < gap:
        issues.append("workspace")
    for index, (a, b) in enumerate(zip(points, points[1:])):
        dim = 0 if a[1] == b[1] else 1
        travel = abs(a[dim]-b[dim])
        if travel not in timing:
            timing[travel] = _timing(request.horizontal, travel)
        nearest = None
        for name, ox, oy, r in obstacles:
            clear, lower, pt = _separation(ox, oy, a, b, radius+r, gap)
            if not clear:
                issues.append(f"leg{index+1}:{name}")
            if nearest is None or lower < nearest[0]:
                nearest = lower, name, [float(pt[0]), float(pt[1]), float(start_z+lift)]
        legs.append(dict(axis="xy"[dim], **timing[travel],
                         closest=dict(gap_lower_mm=float(nearest[0]), obstacle=nearest[1],
                                      center_mm=nearest[2]) if nearest else None))
    vertical = dict(axis="z", **_timing(request.vertical, lift))
    total = sum(leg["move_ms"]+leg["settle_ms"] for leg in [vertical, *legs])
    if total > request.moving_limit_ms:
        issues.append("moving_time")
    path = [[float(x), 0., float(start_z)]]+[[float(a), float(b), float(start_z+lift)] for a, b in points]
    return dict(issues=issues, lane_mm=float(lane), time_ms=total, workspace_margin_mm=float(space),
                points_mm=path, legs=[vertical, *legs])


def _best(x, request, radius, obstacles, lift, start_z, timing):
    def trial(lane):
        return _path(x, lane, request, radius, obstacles, lift, start_z, timing)

    direct = trial(0)
    result = dict(direct=direct, alternatives=[], chosen=None)
    if not direct["issues"]:
        result["chosen"] = direct
        return result
    # First feasible offset in each direction minimizes travel in that family.
    # X travel is fixed. Larger offsets cannot reduce rest-to-rest time.
    pitch = _q(request.lane_pitch_mm)
    for sign in (1, -1):
        failures = {}
        best = None
        for k in range(1, request.lane_steps+1):
            route = trial(sign*k*pitch)
            if not route["issues"]:
                best = route
                break
            for issue in route["issues"]:
                failures[issue] = failures.get(issue, 0)+1
            if {"workspace", "moving_time", "y_stroke", "x_stroke", "z_stroke"} & set(route["issues"]):
                break
        result["alternatives"].append(dict(direction=sign, tested=k, rejected=failures, route=best))
    return result


def _choose(routes, stroke):
    """A common pair of rails must span the union, including opposite Y offsets."""
    from itertools import product

    choices = [[r["chosen"]] if r["chosen"] else
               [v["route"] for v in r["alternatives"] if v["route"]] for r in routes.values()]
    if not all(choices):
        return "no_route"
    winners, best = [], None
    for group in product(*choices):
        lanes = [0, *(_q(p["lane_mm"]) for p in group)]
        span = max(lanes)-min(lanes)
        if span > stroke:
            continue
        key = (max(p["time_ms"] for p in group), sum(p["time_ms"] for p in group),
               sum(map(abs, lanes)), span)
        if best is None or key < best:
            best, winners = key, [group]
        elif key == best:
            winners.append(group)
    if not winners:
        return "shared_y_stroke"
    if len(winners) > 1:
        return "equivalent_routes"
    for report, route in zip(routes.values(), winners[0], strict=True):
        report["chosen"] = route
    return None


def _pose(rack, trial, station, route):
    """Use the nearest point of the long crossing leg, not just its endpoints."""
    req = rack.withdrawal
    crossing, = [leg for leg in route["legs"] if leg["axis"] == "x"]
    point = crossing["closest"]["center_mm"] if crossing["closest"] else route["points_mm"][-1]
    asm = AssemblySpec(**trial["assembly"])
    asm.name, asm.part_no, asm.title = "BufferPass", req.assembly_no, "空筒撤出姿态试验"
    index = rack.stations.index(station)+1
    item = asm.components[index]
    item.place = item.place.model_copy(update=dict(to="ASM.CS_Origin", offset=tuple(point), mode="offset_csys"))
    drawing = DrawingSpec(model=asm.name, sheet="A2", sections="none", balloon_view="top",
                          views=[dict(type=t) for t in ("front", "top", "left", "iso")],
                          title_block=trial["assembly_drawing"]["title_block"],
                          notes=["仅作空筒撤出姿态试验，禁止投产。",
                                 f"原位自左向右第{index}筒移出。",
                                 "直立逐只取放，图示单一姿态。",
                                 "夹具、支承与外部障碍未示。",
                                 "未经现场验证，禁止据此运行。"]).for_ai()
    # A saved SW trial must use copies of the verified originals, with no write to their source directory.
    native = asm.model_copy(deep=True)
    files = {}
    for component in native.components:
        source = rack.capture.plate if component.id == "Base" else rack.capture.cup
        name = PureWindowsPath(source.native).name
        if not name or name.casefold() in files and files[name.casefold()]["file"] != source.native:
            raise ValueError("ambiguous native part filenames for withdrawal")
        files[name.casefold()] = dict(file=source.native, sha256=source.native_sha256)
        component.source = "file:"+name
    return dict(station=station, instance=item.id, center_mm=point, closest=crossing["closest"],
                sources=list(files.values()), native_assembly=native.model_dump(mode="json"),
                assembly=asm.model_dump(mode="json"), assembly_drawing=drawing.planning_payload())


def plan_withdrawal(rack, blank, dims, layout, trial):
    req = rack.withdrawal
    if req.assembly_no.casefold() in {v.casefold() for v in (
            rack.part_no, rack.assembly_no, trial["jobs"][1]["part"]["part_no"])}:
        raise ValueError("a withdrawal pose requires an independent assembly number")
    left, right, bottom, top = map(_q, req.workspace_mm)
    if not (left < right and bottom < top):
        raise ValueError("invalid withdrawal workspace")
    gap = _q(req.gap_mm)
    lift, error = _q(rack.lift_mm), _q(req.lift_error_mm)
    thick, dt = _q(blank.thickness_mm), _q(rack.thickness_tol_mm)
    start_z = thick-_q(blank.recess_mm)
    low, high = start_z-dt-_q(rack.depth_tol_mm), start_z+dt+_q(rack.depth_tol_mm)
    overhead = _q(rack.overhead_mm)-high-_q(layout["envelope"]["max_height_mm"])-lift-error
    lip_gap = low+lift-error-thick-dt
    tracking = _q(req.tracking_mm)
    pickup = (_q(req.pickup_error_mm) if req.pickup_error_mm is not None
              else _q(dims["play"])+_q(rack.position_error_mm))
    centering = max(_q(rack.handling_error_mm), pickup)
    entry = _q(dims["entry_gap"])+_q(rack.handling_error_mm)-centering-tracking
    radius = (_q(layout["envelope"]["max_outside_mm"])/2+centering+tracking+_q(rack.grip_overhang_mm))
    occupied = (_q(dims["diameter"])+_q(rack.diameter_tol_mm))/2+_q(rack.position_error_mm)
    end = _q(req.exit_x_mm)
    past = abs(end)-_q(dims["max_length"])/2-radius
    issues = []
    if past < gap:
        issues.append("not_beyond_end")
    if lip_gap < gap:
        issues.append("lip_crossing")
    if overhead < gap:
        issues.append("headroom")
    if req.pickup_error_mm is None or entry < _q(rack.sliding_clearance_mm):
        issues.append("centering")
    max_center = _q(dims["entry_gap"])+_q(rack.handling_error_mm)-tracking-_q(rack.sliding_clearance_mm)
    report = dict(status="unresolved", issues=issues, basis=req.basis, moving_radius_mm=float(radius),
                  pickup_limit_mm=float(max_center), assumed_offset_mm=float(centering),
                  occupied_radius_mm=float(occupied), lip_gap_mm=float(lip_gap), entry_gap_mm=float(entry),
                  overhead_gap_mm=float(overhead), exit_gap_mm=float(past), routes={}, empty_only=True,
                  production_release=False, native_executed=False,
                  unresolved=["核实空筒、定心和竖直夹持，确认全行程工具及管线包络、制停偏差、障碍范围与支承条件。"
                              "不含出口降落、夹放、返程和带料动作。"])
    if issues:
        return report
    centers = {s: (i-Fraction(len(rack.stations)-1, 2))*_q(dims["pitch"])
               for i, s in enumerate(rack.stations)}
    external = [("keepout:"+key, _q(c.x_mm), _q(c.y_mm), _q(c.radius_mm)) for key, c in req.obstacles.items()]
    timing = {}
    for station, x in centers.items():
        others = [("station:"+s, cx, 0, occupied) for s, cx in centers.items() if s != station]
        report["routes"][station] = _best(x, req, radius, others+external, lift, start_z, timing)
    if problem := _choose(report["routes"], _q(req.horizontal.available_mm)):
        issues.append(problem)
        return report
    selected = {k: v["chosen"] for k, v in report["routes"].items()}
    lanes = [0, *(p["lane_mm"] for p in selected.values())]
    x_limits = [end, *centers.values()]
    station = max(selected, key=lambda s: (selected[s]["time_ms"], abs(selected[s]["lane_mm"])))
    report.update(status="trial", stroke_mm=dict(x=float(max(x_limits)-min(x_limits)), y=max(lanes)-min(lanes),
                                                 z=float(lift)), pose=_pose(rack, trial, station, selected[station]))
    return report
