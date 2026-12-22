"""Rigid horizontal transfer of registered products, hardware and optional opposed jaws."""
from collections import Counter
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.step_pair import _bounds, _mounted, placement
from .learn.tripod import Coordinate, Distance, load_registered_parts
from .product_family import ProductVariant
from .row_lift import LiftStudy
from .row_pad import GripPadSeries
from .row_holding import HoldingStudy, contact_frame, screen_holding, split_patch
from .slot_layout import Length


class OpposedJaws(Strict):
    basis: Label = Field(description="等程对中，指垫张开位相对接板坐标、驱动行程、最小接触区及质量计入依据")
    negative: ProductVariant
    positive: ProductVariant
    stroke_each_mm: Distance
    minimum_patch_mm2: Length
    holding: HoldingStudy | None = None
    extensions: GripPadSeries | None = None

    @model_validator(mode="after")
    def bind_pads(self):
        if self.extensions and not self.holding:
            raise ValueError("pad extensions require a holding study")
        if self.holding and self.holding.pads_sha256 != (self.negative.sha256, self.positive.sha256):
            raise ValueError("holding evidence must identify both installed pads")
        return self


class TransferStudy(Strict):
    basis: Label = Field(description="等高直线横移，工位列中心为原点，列沿 X，工件搬运基准高度 Z=0")
    stroke_mid_x_mm: Coordinate = Field(description="各候选行程中点处的接板底面滑台孔对中点 X")
    install_y_mm: tuple[Coordinate, Coordinate]
    install_z_mm: tuple[Coordinate, Coordinate]
    gap_mm: Distance = Field(description="非配合面所需净距，覆盖运动、定位及制造偏差")
    obstacles: list[ProductVariant] = Field(min_length=1, max_length=8, description="列中心坐标系内的固定障碍 STEP")
    jaws: OpposedJaws | None = None
    lift: LiftStudy | None = None

    @model_validator(mode="after")
    def ordered(self):
        if any(a > b for a, b in (self.install_y_mm, self.install_z_mm)):
            raise ValueError("reversed carriage installation bounds")
        if len({s.name.casefold() for s in self.sources()}) != len(self.sources()):
            raise ValueError("duplicate transfer instance")
        return self

    def sources(self):
        return self.obstacles + ([self.jaws.negative, self.jaws.positive] if self.jaws else [])


def _shift(body, x, y=0., z=0.):
    return _mounted(body, [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z]], copy=False)


def _product_pose(row, direction, datum):
    x, y, z = datum
    ox, oy = row.datum_xy_mm
    if direction == "X":
        return [[1, 0, 0, x-ox], [0, 1, 0, y-oy], [0, 0, 1, z]]
    return [[0, -1, 0, x+oy], [1, 0, 0, y-ox], [0, 0, 1, z]]


def _contact(jaw, part, x, negative, pieces):
    from .learn.row_contact import _patch

    # Right handed rotation: the closing X coordinate becomes the contact-plane normal.
    frame = [[0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, -x]]
    a, b = (_mounted(body, frame) for body in (jaw, part))
    return _patch(a, b, pieces=pieces)[0] if negative else _patch(b, a, pieces=pieces)[0]


def _grip(spec, jaws, body, gap):
    ends = [_bounds(body)[i][0] for i in range(2)]
    travel = [(ends[i]-_bounds(jaws[i])[1-i][0])*(1-2*i) for i in range(2)]
    result = dict(stroke_mm=travel, contact_mm2=[], issues=[], holding_force_verified=False)
    if min(travel) <= gap or max(travel) > spec.stroke_each_mm:
        result["issues"].append("jaw_travel")
    if abs(travel[0]-travel[1]) > 1e-7:
        result["issues"].append("jaw_center")
    if not result["issues"]:
        bands = []
        for i, jaw in enumerate(jaws):
            try:
                pieces = []
                area = _contact(_shift(jaw, travel[i]*(1-2*i)), body, ends[i], i == 0, pieces)
                if spec.holding:
                    bands.append(split_patch(pieces, spec.holding.split_y_mm, area))
                    if i == 1:
                        result["contact_frame"] = contact_frame(ends, bands)
            except (ValueError, RuntimeError):
                result["issues"].append("jaw_contact_unresolved")
                break
            result["contact_mm2"].append(area)
        if any(a < spec.minimum_patch_mm2 for a in result["contact_mm2"]):
            result["issues"].append("jaw_patch")
    return result


class TransferGeometry:
    """Per request. Only the gateway resolves paths. Cache identical interface trials."""
    def __init__(self, board, paths, mounts):
        spec = board.drive.transfer
        bodies, self.units = load_registered_parts(paths, spec.sources())
        self.obstacles = [(s.name, b) for s, b in zip(spec.obstacles, bodies[:len(spec.obstacles)], strict=True)]
        self.jaws = bodies[len(spec.obstacles):]
        self.mounts = mounts
        self.cache = {}
        self.queries = 0

    def _clear(self, moving, obstacle, a, b, gap, axis=0):
        from .learn.shim_entry import _distance, _support_path
        from .learn.step_scene import EPS

        box = tuple(zip(*_bounds(moving)))
        fixed = tuple(zip(*_bounds(obstacle)))
        swept = tuple((lo+a, hi+b) if i == axis else (lo, hi) for i, (lo, hi) in enumerate(box))
        lower = _distance(swept, fixed)
        if lower > gap+EPS:
            return dict(status="separated", lower_bound_mm=lower)
        self.queries += 1
        if self.queries > 512:
            return dict(status="unresolved", reason="geometry_budget")
        return _support_path(moving, obstacle, axis, a, b, gap)

    def evaluate(self, board, report, bodies, plate, name, direction, span, datum, *, count=None):
        drive = board.drive
        rating = drive.ratings[name]
        spec = drive.transfer
        x, y, z = datum
        mid = spec.stroke_mid_x_mm
        reserve = drive.end_allowance_mm
        remaining = rating.usable_stroke_mm/2-span/2-reserve-abs(mid+x)
        issues = []
        if remaining < 0:
            issues.append("transfer_stroke")
        if not all(lo <= v <= hi for v, (lo, hi) in ((-y, spec.install_y_mm), (-z, spec.install_z_mm))):
            issues.append("transfer_installation")
        key = (rating.carriage.sha256, rating.carriage.outward, direction, span, count, tuple(datum))
        if key not in self.cache:
            self.cache[key] = self._geometry(board, report, bodies, plate, name, direction, span, datum, count)
        result = self.cache[key]
        # The same geometry may be shared by axes with different accelerations and grippers.
        if rating.gripper:
            holding = screen_holding(drive, rating, report["drive"]["payload"], report["product_row"]["measured"], result)
            issues.extend(holding["issues"])
            result = dict(result, holding=holding)
        return dict(**result, issues=list(dict.fromkeys(issues+result["geometry_issues"])),
                    stroke_margin_mm=remaining, carriage_x_mm=[-span/2-x, span/2-x],
                    carriage_yz_mm=[-y, -z], production_release=False)

    def _geometry(self, board, report, bodies, plate, name, direction, span, datum, count):
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.gp import gp_Pnt

        drive, row = board.drive, board.product_row
        spec = drive.transfer
        x, y, z = datum
        height = drive.adapter.thickness_mm
        length, width = plate["size_mm"]
        blank = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, height).Solid()
        fixed = {"adapter_stock": blank}
        faces = report["drive_interfaces"]
        for label, source, face, axis, sign, level, pair in (
            ("tool", drive.adapter.tool, faces["tool"], "x", 1, height, plate["centers_mm"][:2]),
            ("carriage", drive.ratings[name].carriage, faces["carriages"][name], "y", -1, 0, plate["centers_mm"][2:]),
        ):
            target = dict(axis=axis, outward=[0, 0, sign], centers_mm=[[u, v, level] for u, v in pair])
            fixed[label] = _mounted(self.mounts[source.sha256], placement(target, face["face"], 1))

        pose = _product_pose(row, direction, datum)
        parts = {s.name: _mounted(b, pose) for s, b in zip(row.variants+row.shared, bodies, strict=True)}
        issues, failures, grips = [], [], {}
        counts = Counter()
        minimum = math.inf

        drop = spec.lift.drop_mm if spec.lift else 0.
        stations = []
        if spec.lift:
            if not count:
                raise ValueError("lift requires station count")
            stations = [-span/2+span*i/max(1, count-1) for i in range(count)]

        def check(label, moving, other, obstacle, a=0., b=0., *, obstacle_in_world=False, axis=0, **phase):
            nonlocal minimum
            finding = self._clear(moving, obstacle, a, b, spec.gap_mm, axis)
            status = finding["status"]
            counts[status] += 1
            if status == "separated":
                minimum = min(minimum, finding["lower_bound_mm"])
            else:
                failures.append(dict(moving=label, against=other, interval_mm=[a, b],
                                     scope=("world_" if obstacle_in_world else "relative_")+"xyz"[axis],
                                     **phase, **finding))
                issues.append("transfer_"+status)

        def sweep(label, moving, left=0., right=0.):
            placed = _shift(moving, -x, -y, -z)
            for other, obstacle in self.obstacles:
                check(label, placed, other, obstacle, -span/2+left, span/2+right, obstacle_in_world=True)

        def at_stops(label, moving, a, b, axis, phase):
            for other, body in fixed.items():
                check(label, moving, other, body, a, b, axis=axis, phase=phase)
            for sx in stations:
                placed = _shift(moving, sx-x, -y, -z)
                for other, obstacle in self.obstacles:
                    check(label, placed, other, obstacle, a, b, axis=axis, obstacle_in_world=True,
                          phase=phase, station_x_mm=sx)

        for label, body in fixed.items():
            sweep(label, body)
        for key, part in parts.items():
            label = "product/"+key
            sweep(label, part)
            if spec.lift:
                at_stops(label, part, -drop, 0., 2, "loaded")
            for other, body in fixed.items():
                check(label, part, other, body)

        if spec.jaws:
            for variant in row.variants:
                grip = grips[variant.name] = _grip(spec.jaws, self.jaws, parts[variant.name], spec.gap_mm)
                issues.extend(grip["issues"])
            # All open-to-closed X positions across the entire transfer, including empty return.
            for i, jaw in enumerate(self.jaws):
                label = "jaw/"+(spec.jaws.negative if i == 0 else spec.jaws.positive).name
                reach = max(0., *(g["stroke_mm"][i] for g in grips.values()))
                a, b = (-reach, 0.) if i else (0., reach)
                sweep(label, jaw, a, b)
                for other, body in fixed.items():
                    check(label, jaw, other, body, a, b)
                for item in row.shared:
                    check(label, jaw, "product/"+item.name, parts[item.name], a, b)
                if spec.lift:
                    # The primary product is separated along X while open (see _grip).
                    # Shared pieces can overhang the open jaws during approach.
                    for item in row.shared:
                        check(label, jaw, "product/"+item.name, parts[item.name], 0., drop, axis=2, phase="open")
                    at_stops(label, _shift(jaw, 0., 0., -drop), a, b, 0, "nest_closure")
                    at_stops(label, jaw, -drop, 0., 2, "open")
                    for variant, g in grips.items():
                        if not g["issues"]:
                            closed = _shift(jaw, (1-2*i)*g["stroke_mm"][i])
                            at_stops(label, closed, -drop, 0., 2, "closed/"+variant)
        extra = {}
        if spec.lift and row.rest:
            from .row_handoff import check_handoff

            start = len(failures)
            handoff = check_handoff(board, report, direction, stations, datum, fixed, parts, self.jaws, grips,
                                    self.obstacles, check)
            handoff["failed_checks"] = len(failures)-start
            if handoff["failed_checks"]:
                issues.append("station_handoff")
            extra["handoff"] = handoff
        # A sufficient vertical shift for this one interface only. Do not apply it
        # to the hardware, cost, load envelope or trajectory without a fresh review.
        top = max(_bounds(b)[1][2] for b in fixed.values())
        bottom = min(_bounds(b)[0][2] for b in [*parts.values(), *self.jaws])
        spacing = dict(hardware_top_mm=top, load_and_jaws_bottom_mm=bottom, signed_gap_mm=bottom-top)
        if spec.lift:
            spacing.update(lower_signed_gap_mm=bottom-top-drop, station_x_mm=stations)
            underside = min(_bounds(b)[0][2] for b in fixed.values())
            load_top = max(_bounds(b)[1][2] for b in [*parts.values(), *self.jaws])
            if load_top < underside:
                spacing.update(hardware_above=True, overhead_clearance_mm=underside-load_top)
        if any(f["against"] in fixed and f["moving"].startswith(("product/", "jaw/"))
               and f["status"] in ("blocked", "contact", "gap_review") for f in failures):
            from .learn.step_scene import EPS

            rise = max(0, math.floor(top+spec.gap_mm+EPS+drop-bottom)+1)
            if rise:
                spacing.update(raise_group_by_mm=rise, suggested_datum_mm=[x, y, z+rise],
                               inside_install_z=spec.install_z_mm[0] <= -z-rise <= spec.install_z_mm[1],
                               applied=False, requires_replan=True)
        return dict(**extra, geometry_issues=list(dict.fromkeys(issues)), failures=failures, grips=grips, vertical=spacing,
                    checked_pairs=dict(counts), clear_pairs_lower_bound_mm=minimum if math.isfinite(minimum) else None,
                    product_to_adapter_mm=pose, scope="sequential_x_z" if spec.lift else "rigid_horizontal_only")
