"""Two-sided flat ring-to-plate trials with optional preload screening."""
import math
from decimal import Decimal
from itertools import combinations
from typing import Generic, Literal, TypeVar

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .guide_screw_check import RouteExport
from .joint_loads import LoadState, distribute_loads
from .joint_preload import JointLoad, Positive, PreloadLimits, preload_window
from .mate_plate import MateCapture, MateRequest
from .ring_plate import _Loss, _Offer, _Size
from .selection_order import Priorities, shortlist
from .screw_geometry import ScrewGeometry, measure_screw
from .slot_layout import Position


class Access(Strict):
    depth_mm: _Size = Field(description="Guaranteed free axial distance from the outer seat")
    center_keepout_mm: _Loss = Field(description="Protected radius about the ring axis, including errors")
    obstacles: list[tuple[Position, Position, _Size]] = Field(
        max_length=128, description="Keep-out columns covering the approach, assembly X,Y,radius in mm")


class Seat(Strict):
    bearing_min_mm: _Size = Field(description="Minimum outer diameter of the flat circular bearing land")
    relief_max_mm: _Size = Field(description="Maximum diameter inside which bearing is not credited")
    tool_diameter_mm: _Size = Field(description="Maximum swept tool diameter, including wobble")
    extra_axial_mm: _Loss = Field(description="Extra axial room required for approach and withdrawal")


class End(Seat):
    diameter_max_mm: _Size
    height_mm: _Size
    height_error_mm: _Loss


class MeasuredBolt(Strict):
    native: Label
    geometry: ScrewGeometry


class ThroughLoading(Strict):
    basis: Label = Field(description="安装坐标下配套板侧的等效外载、载荷路径及系数依据，+Z 拉开")
    residual_min_N: Positive
    ring_pressure_MPa: Positive = Field(description="环板外座面许用平均承压，含材料及实际状态影响")
    plate_pressure_MPa: Positive = Field(description="配套板外座面许用平均承压")
    states: list[LoadState] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def external(self):
        if len({s.case.strip().casefold() for s in self.states}) != len(self.states):
            raise ValueError("duplicate through-fastening load case")
        if any(s.rotation or any(s.gravity_m_s2+s.base_acceleration_m_s2) for s in self.states):
            raise ValueError("supply equivalent forces and couples including inertia, no implicit masses")
        return self


class ThroughProcess(PreloadLimits):
    nut_thread_loss_mm: _Loss = Field(description="两端倒角及不完整牙合计最大轴向损失")


class Kit(_Offer):
    head_side: Literal["ring", "plate", "either"]
    preload: ThroughProcess | None = None
    bolt_sample: MeasuredBolt | None = None
    shank_min_mm: _Size
    bolt_thread: Label
    nut_thread: Label
    profile_verified: bool = Field(strict=True)
    shank_max_mm: _Size = Field(description="Includes thread crest and transition under the head")
    length_mm: _Size = Field(description="Under-head length")
    length_error_mm: _Loss
    first_full_max_mm: _Loss
    tip_loss_max_mm: _Loss
    socket_depth_min_mm: _Size = Field(description="Available tail depth beyond the seated nut")
    head: End
    nut: End
    gauge_bore_mm: _Size = Field(description="Relieved bore for the unthreaded nut gauge only")

    @model_validator(mode="after")
    def geometry(self):
        if self.shank_min_mm > self.shank_max_mm:
            raise ValueError("inverted shank limits")
        if self.length_error_mm >= self.length_mm or self.gauge_bore_mm <= self.shank_max_mm:
            raise ValueError("invalid length interval or gauge bore")
        for e in (self.head, self.nut):
            if (e.height_mm <= e.height_error_mm or e.bearing_min_mm > e.diameter_max_mm
                    or e.relief_max_mm >= e.bearing_min_mm or e.relief_max_mm < self.shank_max_mm):
                raise ValueError("invalid bearing or height interval")
        if self.gauge_bore_mm > self.nut.relief_max_mm:
            raise ValueError("gauge bore would remove credited bearing material")
        return self


class FastenCapture(MateCapture):
    bolt: RouteExport
    nut: RouteExport


OfferType = TypeVar("OfferType")


class FastenInput(Strict, Generic[OfferType]):
    pair: MateRequest
    loading: ThroughLoading | None = None
    capture: FastenCapture | None = None
    assembly_no: Label
    bolt_no: Label
    nut_no: Label
    gauge_material: Label
    basis: Label
    cost_basis: Label
    group: int = Field(strict=True, ge=1, le=12)
    ring_access: Access
    plate_access: Access
    radial_offset_mm: _Loss
    minimum_band_mm: _Size
    minimum_tail_mm: _Loss
    maximum_tail_mm: _Size
    tool_gap_mm: _Loss
    options: dict[Label, OfferType] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def stack(self):
        q = self.pair
        if not self.loading and any(k.preload for k in self.options.values()):
            raise ValueError("preload parameters require simultaneous load cases")
        if not q.ring or self.group > len(q.passages) or q.passages[self.group-1].count != q.ring.interface.count:
            raise ValueError("identify the full ring mounting group, excluding the central bore")
        if self.maximum_tail_mm < self.minimum_tail_mm:
            raise ValueError("invalid projection interval")
        if len({q.part_no, q.ring.part_no, q.assembly_no, self.assembly_no, self.bolt_no, self.nut_no}) != 6:
            raise ValueError("use distinct part and assembly numbers")
        return self


class FastenRequest(FastenInput[Kit]):
    pass


def _mm(value):
    return Decimal(str(value))


def _check(req, pair, holes, kit, loads, *, nominal_trial):
    q = req.pair
    # Rebuild the stack from nominal inputs. A rounded float at an inclusive
    # limit can otherwise reject the very length reported by this solver.
    plate = q.options[pair["selected"]]
    total = _mm(q.ring.interface.thickness_mm)+_mm(plate.thickness_mm)
    loss = _mm(q.source_thickness_error_mm)+_mm(plate.thickness_error_mm)
    low, high = total-loss, total+loss
    dl = _mm(kit.length_error_mm)
    lmin, lmax = _mm(kit.length_mm)-dl, _mm(kit.length_mm)+dl
    nmin = _mm(kit.nut.height_mm)-_mm(kit.nut.height_error_mm)
    nmax = _mm(kit.nut.height_mm)+_mm(kit.nut.height_error_mm)
    pmin, pmax = lmin-high-nmax, lmax-low-nmin
    need = _mm(max(req.minimum_tail_mm, kit.tip_loss_max_mm))
    gap, socket = _mm(req.tool_gap_mm), _mm(kit.socket_depth_min_mm)
    issues = []
    if kit.bolt_thread != kit.nut_thread or not (kit.profile_verified or nominal_trial):
        issues.append("thread_pair")
    if kit.safety != "pass":
        issues.append("safety_"+kit.safety)
    if _mm(kit.first_full_max_mm) > low:
        issues.append("thread_start")
    if pmin < need:
        issues.append("short")
    if pmax > _mm(req.maximum_tail_mm):
        issues.append("long")
    if pmax+gap > socket:
        issues.append("socket_bottom")
    sites = [h["source_center_mm"][:2] for h in holes]
    pitch = min(math.dist(a, b) for a, b in combinations(sites, 2))
    port = q.passages[req.group-1]
    if _mm(kit.shank_max_mm)+2*_mm(req.radial_offset_mm) > _mm(port.envelope_mm):
        issues.append("passage")
    row = dict(issues=issues, projection_mm=[float(pmin), float(pmax)], stack_mm=[float(low), float(high)],
               length_interval_mm=[float(high+nmax+need+dl),
                                   float(low+nmin+min(_mm(req.maximum_tail_mm), socket-gap)-dl)], sides={}, **kit.model_dump())
    if kit.bolt_sample:
        sample = row["measured_sample"] = measure_screw(kit.bolt_sample.geometry)
        tests = dict(length=lmin <= _mm(sample["length_mm"]) <= lmax,
                     head=kit.head.bearing_min_mm <= sample["head_diameter_mm"] <= kit.head.diameter_max_mm,
                     height=abs(_mm(sample["head_height_mm"])-_mm(kit.head.height_mm)) <= _mm(kit.head.height_error_mm),
                     root=sample["root_mm"] <= min(kit.shank_max_mm, kit.head.relief_max_mm),
                     shank=kit.shank_min_mm <= sample["shank_mm"] <= kit.shank_max_mm,
                     tip=sample["tip_chamfer_mm"] <= kit.tip_loss_max_mm)
        issues.extend("sample_"+k for k, passed in tests.items() if not passed)
    for side in ("ring", "plate"):
        is_head = side == kit.head_side
        end = kit.head if is_head else kit.nut
        space = req.ring_access if side == "ring" else req.plate_access
        ring = side == "ring"
        offset = req.radial_offset_mm
        # Bound a full straight withdrawal, including the unseated bolt or nut.
        radius = end.diameter_max_mm/2+offset
        sweep = max(radius, end.tool_diameter_mm/2+offset)
        base = _mm(end.height_mm)+_mm(end.height_error_mm)+_mm(end.extra_axial_mm)
        axial = base+(lmax if is_head else max(0, lmax-low))
        margin = _mm(space.depth_mm)-axial
        # Limit the nominal under-head length by both axial workspaces as well.
        allowed = float(_mm(space.depth_mm)-gap-base-dl+(0 if is_head else low))
        row["length_interval_mm"][1] = min(row["length_interval_mm"][1], allowed)
        nearest = pitch-sweep-radius
        bands, areas, reach, rim_clear, inner_radii = [], [], [], [], []
        for h, (x, y) in zip(holes, sites, strict=True):
            r = math.hypot(x, y)
            distance = r-space.center_keepout_mm
            for cx, cy, obstacle in space.obstacles:
                distance = min(distance, math.hypot(x-cx, y-cy)-obstacle)
            reach.append(min(distance-sweep, nearest))
            if ring:
                outside = pair["trial"]["jobs"][0]["part"]["parameters"]["Outer"]/2-r-q.ring.outer_radius_error_mm
                opening = h["source_diameter_mm"]/2+q.source_radius_error_mm
            else:
                u, v = h["xy_mm"]
                outside = min(pair["width_mm"]/2-abs(u), pair["height_mm"]/2-abs(v))-q.edge_error_mm
                opening = h["max_radius_mm"]
            for other in pair["holes"]:
                if other is h:
                    continue
                other_radius = (other["source_diameter_mm"]/2+q.source_radius_error_mm
                                if ring else other["max_radius_mm"])
                outside = min(outside, math.dist((x, y), other["source_center_mm"][:2])-other_radius)
            rim_clear.append(outside-radius)
            inner = max(opening, end.relief_max_mm/2+offset)
            inner_radii.append(inner)
            outer = min(outside, end.bearing_min_mm/2-offset)
            bands.append(outer-inner)
            areas.append(math.pi*(outer-inner)*(outer+inner) if outer > inner else 0.)
        if min(bands) < req.minimum_band_mm or min(rim_clear) < 0:
            issues.append(side+"_seat")
        if min(reach) < req.tool_gap_mm:
            issues.append(side+"_tool")
        if margin < gap:
            issues.append(side+"_stroke")
        row["sides"][side] = dict(role="head" if is_head else "nut", band_mm=bands, bearing_area_mm2=areas,
                                  bearing_inner_max_mm=max(inner_radii),
                                  rim_clearance_mm=rim_clear, tool_clearance_mm=reach,
                                  required_stroke_mm=float(axial), stroke_margin_mm=float(margin))
    if req.loading:
        process = kit.preload
        if not process:
            issues.append("missing_preload")
        elif not loads:
            issues.append("unscreened_load")
        else:
            if process.retention_status == "unknown":
                issues.append("retention_unknown")
            # Bound full thread even on a rejected short or partially threaded kit.
            start_loss = max(Decimal(0), _mm(kit.first_full_max_mm)-low)
            usable = min(nmin, lmin-high-_mm(kit.tip_loss_max_mm))
            overlap = max(Decimal(0), usable-start_loss-_mm(process.nut_thread_loss_mm))
            limits = {side+"_bearing": _mm(min(row["sides"][side]["bearing_area_mm2"]))*_mm(pressure)
                      for side, pressure in (("ring", req.loading.ring_pressure_MPa),
                                             ("plate", req.loading.plate_pressure_MPa))}
            window = preload_window(process, loads, req.loading.residual_min_N, overlap, extra_limits_N=limits)
            # Invert the same complete-annulus model at the installed upper limit.
            # These are necessary dimensions; a replacement still needs the full forward check.
            peak = max(case["peak_N"] for case in window["cases"])
            required = {}
            for side, pressure in (("ring", req.loading.ring_pressure_MPa), ("plate", req.loading.plate_pressure_MPa)):
                seat = row["sides"][side]
                radius = seat["bearing_inner_max_mm"]
                outer = max(radius+req.minimum_band_mm, math.sqrt(radius**2+peak/(math.pi*pressure)))
                required[seat["role"]] = 2*(outer+req.radial_offset_mm)
            row["requirements"] = dict(peak_N=peak, bearing_min_mm=required,
                                       nut_height_min_mm=float(_mm(process.required_overlap_mm)
                                                               + _mm(process.nut_thread_loss_mm)))
            row["window"] = dict(window, overlap_min_mm=float(overlap),
                                 bearing_limits_N={key: float(v) for key, v in limits.items()})
            issues.extend(window["failures"])
            issues.extend(sorted({f for case in window["cases"] for f in case["failures"]}))
    return row


def _gauge(req, kit, count, bolt):
    q = req.pair
    if bolt:
        name, title, number = "BoltGauge", "螺栓包络规", req.bolt_no
        params = dict(Head=kit.head.height_mm, OD=kit.head.diameter_max_mm, Length=kit.length_mm,
                      Rod=kit.shank_max_mm)
        base = dict(type="shaft", steps=[dict(length="Head", diameter="OD"), dict(length="Length", diameter="Rod")])
    else:
        name, title, number = "NutGauge", "螺母包络规", req.nut_no
        params = dict(Height=kit.nut.height_mm, OD=kit.nut.diameter_max_mm, Bore=kit.gauge_bore_mm)
        base = dict(type="shaft", steps=[dict(length="Height", diameter="OD")], bores=[dict(diameter="Bore")])
    part = PartSpec(name=name, title=title, part_no=number, material=req.gauge_material,
                    surface_treatment="无", parameters=params, base=base)
    sheet = DrawingSpec(model=name, sheet="A3", notes=["试装包络，不含螺纹。", "禁止投产及采购。"],
                        title_block=dict(Project=q.project, revision=q.revision, designer="AI",
                                         Quantity=str(count), QuantityLayout="GBAboveDescription")).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload())


def _trial(req, pair, holes, kit):
    q = req.pair
    base = pair["trial"]
    jobs = [*base["jobs"], _gauge(req, kit, len(holes), True), _gauge(req, kit, len(holes), False)]
    components = list(base["assembly"]["components"])
    stack = pair["source_depth_mm"]+q.options[pair["selected"]].thickness_mm
    top = kit.head_side == "plate"
    spin = [180 if top else 0, 0, 0]
    head = stack+kit.head.height_mm if top else -kit.head.height_mm
    nut = 0 if top else stack
    for i, h in enumerate(holes, 1):
        for name, z in (("Bolt", head), ("Nut", nut)):
            components.append(dict(id=f"{name}{i}", source=f"part:{name}Gauge",
                                   place=dict(mode="fixed", offset=[*h["source_center_mm"][:2], z], rotate=spin)))
    asm = AssemblySpec(name="FastenedFit", title="双面紧固试装", part_no=req.assembly_no, components=components)
    drawing = dict(base["assembly_drawing"], model=asm.name, name="FastenedFit_DRW",
                   notes=["螺栓及螺母为无牙包络规。", "仅供试装，禁止投产及采购。"])
    return dict(jobs=jobs, assembly=asm.model_dump(mode="json"),
                assembly_drawing=DrawingSpec(**drawing).for_ai().planning_payload())


def plate_solids(req, pair):
    from .mate_plate import _solid as plate_solid
    from .ring_plate import _solid as ring_solid

    outer = pair["trial"]["jobs"][0]["part"]["parameters"]["Outer"]
    plate = req.pair.options[pair["selected"]]
    return dict(plate=plate_solid(pair["width_mm"], pair["height_mm"], plate.thickness_mm, pair["holes"]),
                ring=ring_solid(req.pair.ring.interface, outer))


def _expected_solids(req, pair, kit):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse

    from .ir.assembly_resolve import translate
    from .learn.step_pair import _mounted
    from .mate_plate import _cylinder

    head = _cylinder(0, 0, kit.head.diameter_max_mm/2, kit.head.height_mm)
    rod = _cylinder(0, 0, kit.shank_max_mm/2, kit.length_mm)
    bolt = BRepAlgoAPI_Fuse(head, _mounted(rod, translate(0, 0, kit.head.height_mm)[:3]))
    nut = BRepAlgoAPI_Cut(_cylinder(0, 0, kit.nut.diameter_max_mm/2, kit.nut.height_mm),
                         _cylinder(0, 0, kit.gauge_bore_mm/2, kit.nut.height_mm))
    if not bolt.IsDone() or not nut.IsDone():
        raise ValueError("cannot reconstruct gauge solids")
    return dict(**plate_solids(req, pair), bolt=bolt.Shape(), nut=nut.Shape())


def _verify(req, pair, kit, trial, observed):
    from .ir.assembly_resolve import matmul, rotate_xyz, same_frame, translate
    from .learn.step_pair import _bounds, _common, _mounted
    from .learn.step_sections import _compare_solid

    if observed is None:
        raise ValueError("missing fastened assembly readback")
    parts, solids = observed
    expected = _expected_solids(req, pair, kit)
    checks = {k: _compare_solid(solids[k], ref) for k, ref in expected.items()}
    issues = [k+"_export" for k, check in checks.items() if not check["matched"]]
    roles = {"part:RingPlate": "ring", "part:MatePlate": "plate", "part:BoltGauge": "bolt", "part:NutGauge": "nut"}
    occurrences, placed, overlaps = {}, {}, []
    remaining = parts.copy()
    for component in trial["assembly"]["components"]:
        role = roles[component["source"]]
        ref = getattr(req.capture, role)
        place = component["place"]
        pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        hits = [name for name, (path, config, matrix) in remaining.items()
                if (path, config) == (ref.native, ref.configuration) and same_frame(pose, matrix)]
        key = component["id"]
        if len(hits) != 1:
            issues.append(key+"_pose")
            continue
        name, = hits
        occurrences[key] = name
        _, _, actual = remaining.pop(name)
        placed[key] = _mounted(solids[role], actual[:3])
    if remaining:
        issues.append("unexpected_occurrences")
    checked = 0
    if not issues:
        boxes = {k: _bounds(body) for k, body in placed.items()}
        for a, b in combinations(placed, 2):
            checked += 1
            low, high = boxes[a]
            lo, hi = boxes[b]
            if any(high[i] < lo[i] or hi[i] < low[i] for i in range(3)):
                continue
            volume = _common(placed[a], placed[b])
            if volume > 0:
                overlaps.append(dict(first=a, second=b, volume_mm3=volume))
        if overlaps:
            issues.append("interference")
    return dict(matched=not issues, issues=issues, occurrences=occurrences, exports=checks,
                pairs_checked=checked, overlaps=overlaps)


def _directions(req, pair, holes, kit, loads, *, nominal_trial):
    if kit.head_side != "either":
        return _check(req, pair, holes, kit, loads, nominal_trial=nominal_trial)
    alternatives = {side: _check(req, pair, holes, kit.model_copy(update={"head_side": side}), loads,
                                 nominal_trial=nominal_trial)
                    for side in ("ring", "plate")}

    def preference(row):
        # A common price and ranking applies only when both approaches are interchangeable.
        # Preserve the largest minimum free space after rejecting infeasible directions.
        clearance = min(min(end["tool_clearance_mm"]+[end["stroke_margin_mm"]]) for end in row["sides"].values())
        return not row["issues"], clearance

    chosen = max(alternatives.values(), key=preference)
    return dict(chosen, directions=alternatives)


def plan_fastening(req, pair, observed=None, *, catalog=None):
    result = dict(status="hold", production_release=False, purchase_authorized=False, load_verified=False,
                  scope="preload_trial" if req.loading else "geometry_only",
                  basis=req.basis, cost_basis=req.cost_basis, candidates={}, issues=[],
                  pair={k: v for k, v in pair.items() if k not in ("trial", "job")})
    if catalog is not None:
        result.update(catalog=catalog.report, scope="catalog_nominal_trial", thread_verified=False)
    if "trial" not in pair:
        result["issues"].append("pair_unresolved")
        return result
    holes = [h for h in pair["holes"] if h["group"] == req.group]
    if len(holes) != req.pair.ring.interface.count or any(math.hypot(*h["source_center_mm"][:2]) < 1e-6 for h in holes):
        raise ValueError("expected the mounting pattern only")
    loads = []
    if req.loading:
        points = [h["source_center_mm"] for h in holes]
        report, envelopes = distribute_loads(points, (0., 0., 1.), req.loading.states, [])
        result["loading"] = dict(report, inputs=req.loading.model_dump(mode="json"), status="trial_only",
                                 instances=[dict(bolt=f"Bolt{i}", nut=f"Nut{i}", at_mm=pt)
                                            for i, pt in enumerate(points, 1)],
                                 pending=["load_path", "stiffness_and_contact", "prying", "fatigue",
                                          "compression", "retention", "actual_hardware"])
        if not report["not_screened"]:
            loads = [JointLoad(**item) for item in envelopes]
    scores = {}
    kits = {}
    for key, option in req.options.items():
        if catalog is None:
            kit = option
        else:
            kit = catalog.kits[key]
            if not kit:
                result["candidates"][key] = dict(issues=catalog.report["offers"][key]["issues"])
                continue
        kits[key] = kit
        row = result["candidates"][key] = _directions(req, pair, holes, kit, loads,
                                                      nominal_trial=catalog is not None)
        if catalog is not None and req.flat_requirements:
            catalog.check_flats(key, req.flat_requirements, row)
        if not row["issues"]:
            if catalog is None:
                scores[key] = Priorities(kit.residual_risk, kit.total_cost_minor,
                                         kit.manufacturing_difficulty, kit.installation_difficulty)
            else:
                scores[key] = catalog.combined(kit, req.pair.options[pair["selected"]])
                row["combined"] = scores[key]._asdict()
    ranking = result["comparison"] = shortlist(scores, cost_field="total_cost_minor")
    if ranking["status"] != "preferred_for_review":
        result["issues"].append(ranking["status"])
        return result
    selected, = ranking["preferred"]
    result["selected"] = selected
    side = result["head_side"] = result["candidates"][selected]["head_side"]
    kit = kits[selected].model_copy(update={"head_side": side})
    trial = _trial(req, pair, holes, kit)
    if catalog is not None:
        trial["assembly_drawing"]["notes"].insert(1, "仅核公称外形，承载未确认。")
    if req.capture:
        check = result["capture"] = _verify(req, pair, kit, trial, observed)
        if not check["matched"]:
            result["issues"].append("assembly_readback")
            return result
    result["trial"] = trial
    return result
