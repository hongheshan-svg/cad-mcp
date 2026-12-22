"""Size a trial station row from registered product alternatives, a fixed datum and a shared route."""
import math
from decimal import Decimal
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.step_pair import _bounds, _overlap, _volume_center
from .learn.tripod import Coordinate, Distance, load_registered_parts
from .product_family import ProductVariant, _candidates
from .product_closure import ClosureStudy, regions, screen_closure
from .row_probe import TopProbe, register_probe
from .row_rest import RowRest, plan_rest
from .slot_layout import Allowance, _d


class ProductRow(Strict):
    basis: Label
    variants: list[ProductVariant] = Field(min_length=1, max_length=8)
    shared: list[ProductVariant] = Field(default_factory=list, max_length=8,
                                         description="每款随行的共用件，使用同一工艺坐标系")
    count_anchor: Label | None = Field(None, description="工艺文件中的产品规格数量，区别于模块组数")
    datum_xy_mm: tuple[Coordinate, Coordinate] = Field(description="双孔中点在工艺坐标中的 X 和 Y")
    offsets_xy_mm: list[tuple[Coordinate, Coordinate]] = Field(max_length=64,
        description="从原姿态开始逐点平移的绝对偏移量，单位 mm，静止时填空数组")
    edge_allowance_mm: Allowance = Field(description="单边外形、定位及路径偏差上界")
    span_increment_mm: Distance
    rest: RowRest | None = None
    probe: TopProbe | None = None
    closure: ClosureStudy | None = None
    process_x_along: list[Literal["X", "Y"]] = Field(min_length=1, max_length=2,
        description="允许的工艺 +X 方向，X 为排列方向，Y 为孔对连线方向")

    @model_validator(mode="after")
    def unique(self):
        parts = self.variants + self.shared
        if self.closure and len(self.shared) != 1:
            raise ValueError("closure requires one fixed shared part")
        if len({v.name.casefold() for v in parts}) != len(parts) or len({v.sha256 for v in parts}) != len(parts):
            raise ValueError("expected distinct product alternatives and shared parts")
        if len(set(self.process_x_along)) != len(self.process_x_along):
            raise ValueError("duplicate row direction")
        if self.probe and not (self.rest and self.rest.guides):
            raise ValueError("top comparison plate requires a guided rest")
        if self.rest and (g := self.rest.guides):
            if self.offsets_xy_mm:
                raise ValueError("guided rows require straight vertical loading at the datum")
            if self.edge_allowance_mm < g.pose_limit.shift_mm:
                raise ValueError("row allowance must include the seated translation bound")
        return self


def _measure(row, paths):
    parts = row.variants + row.shared
    bodies, bindings = load_registered_parts(paths, parts)
    measured = []
    half = [Decimal(0), Decimal(0)]
    offsets = [(0, 0), *row.offsets_xy_mm]
    for i, (part, body, units) in enumerate(zip(parts, bodies, bindings, strict=True)):
        low, high = _bounds(body)
        volume, centroid = _volume_center(body)
        if not all(0 < b-a <= 10000 for a, b in zip(low, high)) or not volume > 0:
            raise ValueError("invalid product body")
        # Fixed datum across alternatives. Linear translations attain their
        # coordinate extrema at the waypoints, including the starting pose.
        limits = []
        # For each coordinate, bound the cross term of rotation about
        # the common datum. Translation is already in edge_allowance_mm.
        reach = [max(abs(a-c), abs(b-c)) for a, b, c in zip(low, high, row.datum_xy_mm)]
        for axis, center in enumerate(row.datum_xy_mm):
            shifts = [_d(off[axis]) for off in offsets]
            a = _d(low[axis]) - _d(center) + min(shifts)
            b = _d(high[axis]) - _d(center) + max(shifts)
            if row.rest and row.rest.guides:
                angular = reach[1-axis]*math.sin(math.radians(row.rest.guides.pose_limit.yaw_deg))
                a, b = -_d(reach[axis]+angular), _d(reach[axis]+angular)
            half[axis] = max(half[axis], -a, b)
            limits.append([float(a), float(b)])
        measured.append(dict(name=part.name, shared=i >= len(row.variants), sha256=part.sha256,
                             units=units, volume_mm3=volume, centroid_mm=centroid, low_mm=low, high_mm=high,
                             relative_sweep_xy_mm=limits))
    overlaps = []
    for i, j in combinations(range(len(parts)), 2):
        if j < len(row.variants):
            continue
        volume, common = _overlap(bodies[i], bodies[j])
        if not math.isfinite(volume) or volume < 0:
            raise ValueError("invalid product overlap")
        if volume:
            overlaps.append(dict(parts=[parts[i].name, parts[j].name], common_mm3=volume,
                                 regions=regions(common)))
    span = [2*(v+_d(row.edge_allowance_mm)) for v in half]
    return measured, overlaps, span, bodies


def _limits(board, data, count, unrounded_x):
    """Keep the stated edge allowance. Show the footprint deficit without relaxing it."""
    pitch = _d(data["pitch_mm"])
    across = _d(board.max_width_mm) - _d(data["width_mm"])
    along = _d(board.max_length_mm) - _d(data["length_mm"])
    # How many could fit at this pitch, disregarding timing and machining?
    available = along + pitch*(count-1)
    capacity = 0 if across < 0 or available < 0 else int(available // pitch) + 1
    # Relax only grid rounding, never the working span, end margins or gap losses.
    step = unrounded_x + _d(board.min_gap_mm) + _d(board.gap_loss_mm)
    if bank := board.receiver_bank:
        step = max(step, _d(bank.width_mm)+_d(bank.gap_mm)+_d(bank.gap_loss_mm))
    floor = 2*_d(board.end_margin_mm) + unrounded_x + (count-1)*step
    return dict(space_left_xy_mm=[float(along), float(across)], footprint_capacity=capacity,
                length_lower_bound_mm=float(floor), length_deficit_before_rounding_mm=float(
                    max(0, floor-_d(board.max_length_mm))))


def _station_frames(row, direction, centers):
    # Only XY is known. These affine maps must not imply verified Z seating.
    ox, oy = row.datum_xy_mm
    frames = []
    for x, _ in centers[::2]:
        if direction == "X":
            frames.append([[1, 0, x-ox], [0, 1, -oy]])
        else:
            frames.append([[0, -1, x+oy], [1, 0, -ox]])
    return frames


def resolve_product_row(request, report, ends, paths, *, geometry=None):
    """Resolve layout inputs before the ordinary board, stack and export checks."""
    from .module_board import _up, plan_board

    board, service = request.board, report["service"]
    if not service:
        raise ValueError("product_row requires a routed operation and timing assumptions")
    row = board.product_row
    if row.rest and not board.stack:
        raise ValueError("station rests require the upper board of a stack")
    measured, overlaps, span, bodies = _measure(row, paths)
    issues, options = [], []
    declared = service["declared_count"]
    active = board.active if board.active is not None else (
        declared if declared is not None else service["min_active_for_bounds"])
    counts = _candidates(report["paragraphs"])["count_anchor"]
    anchor = row.count_anchor
    if anchor is None and len(counts) == 1:
        anchor = next(iter(counts))
    if anchor is not None or counts:
        if counts.get(anchor) != len(row.variants):
            issues.append("variant_count")
    else:
        report["unresolved"].append("未识别产品规格总数，另核全部换型范围")
    if active is None or not 2 <= active <= 24 or not any(
            v["active"] == active and v["within_limit"] for v in service["trials"]):
        issues.append("capacity")
    if declared and active != declared:
        report["unresolved"].append("指定试排数量与工艺模块组数不同，确认替代方案")
    if overlaps:
        report["unresolved"].append("共用件与产品存在原始实体重叠，核查构型、姿态和工艺状态")
    if row.rest:
        report["unresolved"].append("三点承托另核夹持、防脱、实际重心、载荷、接触应力和实际进退路径")
        if row.rest.guides:
            report["unresolved"].append("四柱仅校验标称垂直放入和落座后连续平移转角边界，另核装反、抬起、倾斜及实际制造公差")
    report["unresolved"].append("按固定姿态平移试排，另核夹具、执行件、转动、Z 向空间、换型及检修路径")
    layout = report["product_row"] = dict(
        inputs=row.model_dump(mode="json"), measured=measured, overlaps=overlaps,
        process_span_mm=list(map(float, span)), active=active, declared_count=declared,
        count_candidates=counts, count_anchor=anchor, options=options, selected=None,
                issues=issues, geometry_only=True, production_release=False, purchase_authorized=False,
                selection_basis="minimum_board_stock_area", seating_verified=False)
    if row.closure:
        layout["closure"] = screen_closure(row, report, bodies, overlaps)
        report["unresolved"].append("沿单轴靠近只试算刚性首次接触，核对工序前后产品构型、实测高度和允许变形，禁止按重叠量设定行程")
    candidates = []
    if not issues:
        for direction in row.process_x_along:
            xy = span if direction == "X" else span[::-1]
            minimum = [max(width, *(_d(end["symmetric_span_mm"][k]) for end in ends))
                       for k, width in enumerate(xy)]
            sizes = [_up(v, _d(row.span_increment_mm)) for v in minimum]
            trial = dict(process_x_along=direction, required_xy_mm=list(map(float, minimum)),
                         rounded_xy_mm=list(map(float, sizes)), issues=[])
            options.append(trial)
            if board.envelope_x_mm is not None:
                sizes = [_d(board.envelope_x_mm), _d(board.envelope_y_mm)]
                if any(a < b for a, b in zip(sizes, minimum)):
                    trial["issues"].append("envelope_understated")
                    continue
            if max(sizes) > 10000:
                trial["issues"].append("space")
                continue
            resolved = board.model_copy(update=dict(active=active, envelope_x_mm=float(sizes[0]),
                                                     envelope_y_mm=float(sizes[1])))
            candidate = request.model_copy(update={"board": resolved})
            probe = dict(service=service, flow_diagram=report["flow_diagram"], unresolved=[])
            plan_board(candidate, probe, ends)
            data = probe["board"]
            trial.update({k: data[k] for k in ("issues", "pitch_mm", "length_mm", "width_mm",
                                               "net_gap_mm", "net_web_mm", "traverse") if k in data})
            if "pitch_mm" in data:
                trial.update(_limits(resolved, data, active, sizes[0] if board.envelope_x_mm is not None else minimum[0]))
            if probe["jobs"]:
                if row.rest:
                    rest = trial["rest"] = plan_rest(row, bodies, direction, resolved, data, measured=measured)
                    if not rest["issues"] and row.probe and row.probe.registration:
                        register_probe(row, rest, span)
                        rest["issues"].extend(rest["registration"]["issues"])
                    if rest["issues"]:
                        trial["issues"].extend(rest["issues"])
                        continue
                area = _d(data["length_mm"])*_d(data["width_mm"])
                trial["stock_area_mm2"] = float(area)
                trial["process_to_board_xy_mm"] = _station_frames(row, direction, data["centers_mm"])
                candidates.append((area, len(options)-1, candidate))
        if candidates and board.drive:
            from .row_drive import choose_drive

            layout["selection_basis"] = "axis_then_board_area"
            valid = choose_drive(request, report, [(options[i]["process_x_along"], options[i]["pitch_mm"], active)
                                                    for _, i, _ in candidates], geometry=geometry, bodies=bodies)
            for _, i, _ in candidates:
                if options[i]["process_x_along"] not in valid:
                    options[i]["issues"].append("drive_selection")
            candidates = [c for c in candidates if not options[c[1]]["issues"]]
        if candidates:
            _, layout["selected"], winner = min(candidates)
            if row.rest and row.rest.guides:
                reverse = options[layout["selected"]]["rest"]["guides"]["reverse_loading"]
                if reverse["nominal_collision_free"]:
                    report["unresolved"].append("工件绕基准反转 180° 后仍无名义实体干涉，须独立防反或判向")
                    if reverse["partial_contact"]:
                        report["unresolved"].append("反向落座时承托面接触不完整，核查偏载及倾覆风险")
            return winner
        issues.append("row_layout")
    report.update(jobs=[], board=dict(issues=list(issues), production_release=False))
    return None
