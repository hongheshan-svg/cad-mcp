"""Outside-head solid of revolution swept by a straight socket driver."""
import math
from decimal import Decimal

from pydantic import Field, model_validator

from .axial_neighbors import AxialNeighbors, check_neighbors
from .ir import PartSpec
from .ir.assembly import ComponentSpec, MountingSite
from .ir.common import Strict
from .slot_layout import Allowance, Length, _d
from .socket_access import SocketAccess, _sections, _travel, plan_socket_access


class AxialSection(Strict):
    """Known concentric material, independent of minimum passage allowances."""
    site_index: int = Field(strict=True, ge=0, description="对应 sites 下标，从 0 开始")
    owner: str = Field(min_length=1, max_length=128)
    span_mm: tuple[Allowance, Length] = Field(description="从沉孔肩部向外量的起止距离")
    bore_mm: Allowance = Field(description="同轴等径通孔直径，实心填 0")
    outer_mm: Length = Field(description="从通孔边到该直径须整圈连续有料，须覆盖相交段的包络直径")

    @model_validator(mode="after")
    def valid_section(self):
        if not self.owner.strip() or self.span_mm[0] >= self.span_mm[1] or self.bore_mm >= self.outer_mm:
            raise ValueError("expected a named section of positive thickness and radial width")
        return self


class SocketSweep(Strict):
    access: SocketAccess
    driver_code: str = Field(min_length=1)
    sites: list[MountingSite] = Field(min_length=1, max_length=256)
    prefix: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9]{0,22}$")
    head_height_mm: Length = Field(description="从沉孔肩部到螺钉外端面的轴向高度")
    face_error_mm: Allowance = Field(description="端面相对肩部的轴向位置误差上界")
    offset_mm: Allowance = Field(description="相对名义通道轴的总径向偏差上界，含偏心和位置误差")
    neighbors: AxialNeighbors | None = None
    sections: list[AxialSection] = Field(default_factory=list, max_length=1024,
                                         description="可选的同轴实料截面，逐段复算扫掠包络重叠体积和形心")

    @model_validator(mode="after")
    def compatible(self):
        if any(section.site_index >= len(self.sites) for section in self.sections):
            raise ValueError("unknown section site")
        if self.driver_code not in {d.code for d in self.access.drivers}:
            raise ValueError("unknown driver")
        if self.head_height_mm <= self.face_error_mm or self.offset_mm < self.access.centering_mm:
            raise ValueError("invalid face height or missing centering allowance")
        for i, site in enumerate(self.sites):
            if (site.hole_type != "counterbore" or not all(
                    math.isfinite(q) and abs(q) <= 1e6 for q in
                    (*site.entry_mm, site.web_mm, site.seat_diameter_mm, site.seat_depth_mm))):
                raise ValueError("expected finite counterbore positions and dimensions")
            if any(math.dist(site.entry_mm, s.entry_mm) < 1e-6 for s in self.sites[:i]):
                raise ValueError("duplicate position")
            screw = self.access.removal
            if screw:
                seat = self.access.layers[screw.seat_layer]
                depth = _d(site.seat_depth_mm)-_d(self.head_height_mm)+_d(self.face_error_mm)
                if (seat.owner != site.plate or _d(seat.span_mm[1]) < depth
                        or seat.bore_min_mm > site.seat_diameter_mm or seat.offset_max_mm < self.offset_mm
                        or _d(screw.overall_max_mm) <= _d(self.head_height_mm)+_d(self.face_error_mm)
                        or screw.head_diameter_max_mm <= site.clearance_diameter_mm):
                    raise ValueError("screw or passage does not cover the specified counterbore")
        return self


def _profile(req, driver):
    return swept_profile(req.access, driver, head_height_mm=req.head_height_mm,
                         face_error_mm=req.face_error_mm, offset_mm=req.offset_mm)


def swept_profile(a, driver, *, head_height_mm, face_error_mm, offset_mm):
    """Continuous outside envelope as (axial end, diameter) from the bearing shoulder for removal."""
    lo = _d(a.insertion_mm) - _d(a.depth_error_mm)
    hi = _d(a.insertion_mm) + _d(a.depth_error_mm)
    # Clip at the moving face BEFORE taking the union over face positions.
    # The first 2*face_error span accounts for both extremes of face position.
    intervals = []
    # A removal probe starts on the bearing shoulder. Do not sweep the
    # full head diameter into the shank hole below that shoulder.
    shift = Decimal(0)
    padding = 2*(_d(offset_mm) + _d(a.passage_gap_mm))
    if a.removal:
        shift = _d(head_height_mm)-_d(face_error_mm)
        end = _d(head_height_mm)+_d(face_error_mm)+_d(a.removal.follow_mm)
        intervals.append((Decimal(0), end, _d(a.removal.head_diameter_max_mm)+padding))
    for start, end, diameter in _sections(driver):
        last = end - lo + _travel(a)
        if last <= 0:
            continue
        intervals.append((shift + max(Decimal(0), start-hi), shift + last + 2*_d(face_error_mm),
                          diameter + padding))
    bounds = sorted({p for x, y, _ in intervals for p in (x, y)})
    rows = []
    for left, right in zip(bounds, bounds[1:]):
        width = max(d for x, y, d in intervals if x <= left and y >= right)
        if rows and rows[-1][1] == width:
            rows[-1] = (right, width)
        else:
            rows.append((right, width))
    return rows


def _section_overlap(section, site, rows, origin):
    low, high = map(_d, section.span_mm)
    bore = _d(section.bore_mm)
    area_length = moment = Decimal(0)
    touch = False
    start = origin
    for end, diameter in rows:
        stop = origin + end
        a, b = max(start, low), min(stop, high)
        start = stop
        if b < a or diameter < bore:
            continue
        if diameter > _d(section.outer_mm):
            raise ValueError("section material does not cover the sweep diameter")
        touch = True
        weight = (diameter-bore)*(diameter+bore)*(b-a)
        area_length += weight
        moment += weight*(a+b)/2
    center = None
    if area_length:
        distance = float(_d(site.web_mm) + moment/area_length)
        center = [p-distance*n for p, n in zip(site.entry_mm, site.inward)]
    return dict(site_index=section.site_index, owner=section.owner, span_mm=list(section.span_mm),
                status="overlap" if area_length else "contact" if touch else "clear",
                volume_mm3=math.pi*float(area_length)/4, centroid_mm=center)


def plan_socket_sweep(request: SocketSweep) -> dict:
    a = request.access
    index = next(i for i, d in enumerate(a.drivers) if d.code == request.driver_code)
    candidate = plan_socket_access(a)["candidates"][index]
    rows = _profile(request, a.drivers[index])
    result = dict(driver=request.driver_code, geometry_only=True, production_release=False,
                  access=candidate, status="hold", probe=None, components=[], seats=[],
                  pending=["external_geometry", "other_fasteners", "hand_space", "torque"])
    if not rows:
        return result
    parameters, steps = {}, []
    prev = Decimal(0)
    for i, (end, diameter) in enumerate(rows, 1):
        length, dia = f"Span{i}", f"Dia{i}"
        parameters[length], parameters[dia] = float(end-prev), float(diameter)
        steps.append(dict(length=length, diameter=dia))
        prev = end
    name = request.prefix + "Sweep"
    title = "螺钉与工具抽出包络" if a.removal else "工具插拔扫掠包络"
    part = PartSpec(name=name, part_no="TEST-" + request.prefix, title=title,
                    material="Q235", parameters=parameters, base=dict(type="shaft", steps=steps),
                    properties={"ReviewStatus": "仅作空间试验，材料占位，禁止生产或计入产品明细。"})
    result["probe"] = part.model_dump(mode="json")
    height = _d(request.head_height_mm)-_d(request.face_error_mm)
    origin_height = Decimal(0) if a.removal else height
    if a.removal:
        result["pending"].extend(["thread_release", "shank_passage", "screw_retention"])
    starts = [Decimal(0)] + [end for end, _ in rows[:-1]]
    # Worst position of the rear end with the driver still inserted.
    driver = a.drivers[index]
    tail = _d(driver.straight_mm)+sum(_d(s.length_mm) for s in driver.tail)-_d(a.insertion_mm)-_d(a.depth_error_mm)
    for i, site in enumerate(request.sites, 1):
        x, y, z = (-q for q in site.inward)
        angles = (0., math.degrees(math.atan2(math.hypot(x, y), z)), math.degrees(math.atan2(y, x)) if x or y else 0.)
        origin = [p-(site.web_mm+float(origin_height))*n for p, n in zip(site.entry_mm, site.inward)]
        inst = ComponentSpec(id=f"{request.prefix}_{i}", source="part:"+name,
                             place=dict(mode="offset_csys", offset=origin, rotate=angles))
        result["components"].append(inst.model_dump(mode="json"))
        # Include both adjacent diameters on a shoulder plane. Touching is a hold.
        lip = _d(site.seat_depth_mm)-height
        limit = _d(site.seat_depth_mm)-origin_height
        widest = max((d for start, (_, d) in zip(starts, rows) if start <= limit), default=None)
        gap = None if widest is None else (_d(site.seat_diameter_mm)-widest)/2
        withdrawn = _travel(a)-_d(a.insertion_mm)-_d(a.depth_error_mm)-max(0, lip)
        outside = tail-max(0, lip)
        result["seats"].append(dict(id=inst.id, plate=site.plate, tap=site.tap,
                                    gap_mm=None if gap is None else float(gap),
                                    withdrawal_margin_mm=float(withdrawn), outside_margin_mm=float(outside),
                                    blocked=(gap is not None and gap <= 0) or min(withdrawn, outside) <= 0))
    if request.neighbors is not None:
        bands = [(origin_height + start, origin_height + end, diameter)
                 for start, (end, diameter) in zip(starts, rows, strict=True)]
        result["neighbors"] = check_neighbors(request.neighbors, request.sites, bands)
        for hit in result["neighbors"]["candidates"]:
            result["seats"][hit["site_index"]]["blocked"] = True
    if request.sections:
        checks = [_section_overlap(section, request.sites[section.site_index], rows, origin_height)
                  for section in request.sections]
        result["section_checks"] = checks
        for check in checks:
            if check["status"] != "clear":
                result["seats"][check["site_index"]]["blocked"] = True
    if candidate["installed"]["feasible"] and not any(s["blocked"] for s in result["seats"]):
        result["status"] = "review_only"
    return result
