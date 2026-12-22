"""Quasi-static screening of a directly supported plate, optionally with edge stops."""
import math
from collections import Counter
from decimal import ROUND_CEILING, ROUND_FLOOR
from itertools import combinations, product

from pydantic import Field, model_validator

from .arm_mount import seat_trial
from .drawing_delivery import Label
from .drill_arm import arm_trial, select_arm
from .drill_side import EdgeLayout, SideLoads, screen_edges
from .handoff_trial import NativePart
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .learn.rest_clamp import _weights
from .slot_layout import Allowance, Length, Position, _d
from .standards import tap_drill


class Contact(Strict):
    center_mm: tuple[Position, Position]
    diameter_mm: Length
    error_mm: Allowance = Field(description="接触圆及法向合力相对名义中心的最大平面偏移")
    area_min_mm2: Length = Field(description="有效承压面积保证下界，含尺寸和接触损失")
    mean_limit_mpa: Length
    capacity_n: Length

    @model_validator(mode="after")
    def check_area(self):
        if self.area_min_mm2 > math.pi*(self.diameter_mm/2)**2:
            raise ValueError("effective area exceeds contact disk")
        return self

    @property
    def limit(self):
        return min(self.capacity_n, self.area_min_mm2*self.mean_limit_mpa)


class ContactLayout(Strict):
    edges: EdgeLayout | None = None
    pads: dict[Label, Contact] = Field(min_length=3, max_length=3)
    clamps: dict[Label, Contact] = Field(min_length=1, max_length=8)


class FixtureDrawing(Strict):
    workpiece: NativePart
    arm_number_prefix: Label | None = Field(default=None, max_length=48,
                                            description="既有压臂图号前缀，复用时另核原生摘要、规格及标题栏")
    part_no: Label = Field(max_length=48)
    gauge_number_prefix: Label | None = Field(default=None, max_length=48,
                                               description="既有量规图号前缀，仅作编号。复用前另核规格和原生摘要")
    revision: Label
    pad_height_mm: Length
    tip_height_mm: Length


class FixtureLoads(Strict):
    side: SideLoads | None = None
    basis: Label = Field(max_length=1024, description="单板水平装夹、法向载荷、压点误差、有效面积及限值的依据")
    weight_n: tuple[Allowance, Length]
    centroid_mm: tuple[Position, Position]
    centroid_error_mm: Allowance
    thrust_n: tuple[Position, Position] = Field(description="沿进刀方向为正，含切入、钻削、退刀的有符号极值")
    moment_abs_nmm: tuple[Allowance, Allowance] = Field(description="附加倾覆力矩绝对上界，绕零件 X、Y 轴")
    minimum_reaction_n: Length = Field(ge=1e-5)
    clamp_range_n: tuple[Length, Length] = Field(description="每个压点的实际允许力区间，所有压点采用同一设定值")
    clamp_error_n: Allowance
    increment_n: Length = Field(ge=1e-6)
    edge_reserve_mm: Length = Field(description="除接触圆偏移外，对外边和所有孔口预留的工艺及尺寸误差")

    @model_validator(mode="after")
    def ordered(self):
        if any(lo > hi for lo, hi in (self.weight_n, self.thrust_n, self.clamp_range_n)):
            raise ValueError("unordered fixture force interval")
        return self


def _land(model, request, setup):
    layout = setup.contacts
    if set(layout.pads) & set(layout.clamps):
        raise ValueError("pads and clamps require distinct fixture bounds")
    holes = []
    for h in model.holes:
        if h.face not in ("top", "bottom") or h.slot or h.at is not None or h.type not in (
                "simple", "tapped", "clearance", "counterbore", "countersink"):
            raise ValueError("direct seating requires only parallel circular holes")
        radius = max(h.max_dia, h.nominal if h.type == "tapped" else 0, h.drill)/2
        radius += max(0., (h.diameter_tolerance or (0, 0))[1])/2
        holes.extend((i.xyz[:2], radius) for i in h.instances)
    box = model.bbox
    results = {}
    for group in (layout.pads, layout.clamps):
        disks = {}
        for name, contact in group.items():
            x, y = contact.center_mm
            radius = contact.diameter_mm/2 + contact.error_mm
            bound = setup.bounds.get(name)
            top = -request.limits.stock_mm[0] if group is layout.pads else 0.
            if (not bound or bound.top_mm < top or any(
                    v-radius < low or v+radius > high
                    for v, low, high in zip((x, y), bound.low_mm, bound.high_mm))):
                raise ValueError("fixture envelope must cover contact: "+name)
            border = min(x-box.xmin, box.xmax-x, y-box.ymin, box.ymax-y)
            closest = min(math.dist((x, y), p)-r for p, r in holes)
            results[name] = min(border, closest)-radius-request.loads.edge_reserve_mm
            disks[name] = (contact.center_mm, radius)
        for a, b in combinations(disks, 2):
            gap = math.dist(disks[a][0], disks[b][0])-disks[a][1]-disks[b][1]
            results[a] = min(results[a], gap)
            results[b] = min(results[b], gap)
    return results, holes


def _corners(pads):
    # Bound each pad's error disk by its enclosing square. With all other
    # coordinates fixed, each reaction is linear-fractional in the remaining
    # coordinate. Its extrema are at endpoints if the determinant keeps sign.
    corners = []
    for pad in pads:
        x, y = pad.center_mm
        d = pad.error_mm
        corners.append(list(product((x-d, x+d), (y-d, y+d))) if d else [(x, y)])
    sign = None
    rows = []
    for points in product(*corners):
        (x, y), (u, v), (s, t) = points
        det = (u-x)*(t-y)-(v-y)*(s-x)
        if abs(det) <= 1e-8 or (sign is not None and sign != (det > 0)):
            return []
        sign = det > 0
        rows.append(list(_weights(points)))
    return rows


def _lines(weights, layout, loads, points, radial_error):
    for i, (a, b, c) in enumerate(weights):
        gradient = math.hypot(b, c)

        def share(xy, error):
            k = a + b*xy[0] + c*xy[1]
            return k-gradient*error, k+gradient*error

        gravity = [f*k for k in share(loads.centroid_mm, loads.centroid_error_mm) for f in loads.weight_n]
        torque = abs(b)*loads.moment_abs_nmm[1]+abs(c)*loads.moment_abs_nmm[0]
        # Hole 0 denotes the idle state with no drilling thrust.
        cases = [(0., 0, 0.)]
        for j, point in enumerate(points, 1):
            cases.extend((f*k, j, f) for k in share(point, radial_error) for f in loads.thrust_n)
        contacts = [share(t.center_mm, t.error_mm) for t in layout.clamps.values()]
        for side, extreme, direction in ((0, min, -1), (1, max, 1)):
            thrust, hole, force = extreme(cases)
            coeffs = [pair[side] for pair in contacts]
            spread = loads.clamp_error_n*sum(map(abs, coeffs))
            initial = extreme(gravity)+thrust+direction*(torque+spread)
            yield i, side, initial, sum(coeffs), hole, force


def screen_fixture(model, points, request, setup):
    """Intersect all contact constraints before comparing setup costs."""
    loads, layout = request.loads, setup.contacts
    land, holes = _land(model, request, setup)
    result = dict(basis=loads.basis, land_margin_mm=land, production_release=False)
    if min(land.values()) <= 0:
        return dict(result, status="contact_conflict")
    if loads.side:
        edge = result["edges"] = screen_edges(model, points, request, setup, holes)
        if edge["status"] != "side_screen_passed":
            return dict(result, status=edge["status"])
        combined = tuple(a+b for a, b in zip(loads.moment_abs_nmm, edge["added_moment_abs_nmm"]))
        result["combined_moment_abs_nmm"] = combined
        loads = loads.model_copy(update=dict(moment_abs_nmm=combined))
    pads = list(layout.pads.values())
    names = list(layout.pads)
    corners = _corners(pads)
    if not corners:
        return dict(result, status="unstable_support_geometry")
    result["support_corner_count"] = len(corners)
    low, high = loads.clamp_range_n
    low += loads.clamp_error_n
    high = min(high, *(tip.limit for tip in layout.clamps.values()))-loads.clamp_error_n
    lower, upper = dict(source="clamp_min"), dict(source="clamp_limit")
    lines = []
    for weights in corners:
        for line in _lines(weights, layout, loads, points, request.radial_error_mm):
            i, side, initial, slope, hole, thrust = line
            lines.append(line)
            # Express both sides as coefficient * command >= rhs.
            coefficient = -slope if side else slope
            rhs = initial-pads[i].limit if side else loads.minimum_reaction_n-initial
            witness = dict(source="pad_limit" if side else "minimum_reaction", pad=names[i],
                           hole=hole, thrust_n=thrust)
            if coefficient == 0:
                if rhs > 0:
                    return dict(result, status="uncontrollable_reaction", conflict=witness)
            elif coefficient > 0 and rhs/coefficient > low:
                low, lower = rhs/coefficient, witness
            elif coefficient < 0 and rhs/coefficient < high:
                high, upper = rhs/coefficient, witness
    result.update(lower=dict(lower, command_n=low), upper=dict(upper, command_n=high))
    if high < low:
        return dict(result, status="no_force_window")
    step = _d(loads.increment_n)
    first = (_d(low)/step).to_integral_value(rounding=ROUND_CEILING)*step
    last = (_d(high)/step).to_integral_value(rounding=ROUND_FLOOR)*step
    if last < first:
        return dict(result, status="no_grid_setting")
    command = float(first+((last-first)//(2*step))*step)
    if setup.arm:
        arm = result["arm"] = select_arm(model, request, setup, first, last, step)
        if arm["status"] != "arm_screen_passed":
            return dict(result, status=arm["status"])
        command = arm["trial"]["command_n"]
    reactions = {}
    for j, (name, pad) in enumerate(layout.pads.items()):
        extrema = [(initial+slope*command, hole, force) for i, _, initial, slope, hole, force in lines if i == j]
        minimum, maximum = min(extrema), max(extrema)
        if minimum[0] < loads.minimum_reaction_n or maximum[0] > pad.limit:
            return dict(result, status="reaction_recheck_failed")
        reactions[name] = dict(minimum_n=minimum[0], maximum_n=maximum[0], limit_n=pad.limit,
                               minimum_hole=minimum[1], maximum_hole=maximum[1],
                               mean_max_mpa=maximum[0]/pad.area_min_mm2)
    tip_max = command+loads.clamp_error_n
    return dict(result, status="vertical_screen_passed", grid_n=[float(first), float(last)],
                trial_per_clamp_n=command, reactions=reactions,
                clamp_mean_max_mpa={name: tip_max/tip.area_min_mm2 for name, tip in layout.clamps.items()})


def _gauge_drawings(parts, assembly, revision):
    counts = Counter(c.source for c in assembly.components)
    drawings = []
    for part in parts:
        quantity = counts["part:"+part.name]
        if not quantity:
            raise ValueError("unreferenced contact gauge")
        spec = DrawingSpec(model=part.name, name=part.name+"_Detail", sheet="A3", orientation="landscape",
                           part_left_reserve_mm=25, sections="none",
                           title_block=dict(Project=assembly.name, designer="AI", revision=revision,
                                            Quantity=str(quantity), QuantityLayout="GBAboveDescription"),
                           notes=["仅作接触位置复核，材料为占位。", "禁止采购、加工及上机使用。"]).for_ai()
        drawings.append(spec.planning_payload())
    return drawings


def fixture_trial(model, request, selected):
    """Show contact gauges and optional closed arms without fasteners, table or actuator."""
    trial = request.fixture_drawing
    setup = request.setups[selected]
    prefix_no = trial.gauge_number_prefix or trial.part_no
    if (trial.workpiece.file.casefold() != (model.name+".SLDPRT").casefold()
            or trial.part_no.casefold() == model.part_no.casefold()):
        raise ValueError("match the source filename and use a distinct assembly number")
    components = [dict(id="Workpiece", source="file:"+trial.workpiece.file, place=dict(mode="fixed"))]
    parts, contacts = {}, {}
    for prefix, title, group, height, z in (
            ("Pad", "支承接触量规", setup.contacts.pads, trial.pad_height_mm, model.bbox.zmin-trial.pad_height_mm),
            ("Tip", "压点接触量规", setup.contacts.clamps, trial.tip_height_mm, model.bbox.zmax)):
        for index, (key, contact) in enumerate(group.items(), 1):
            if prefix == "Tip" and height > setup.bounds[key].top_mm:
                raise ValueError("clamp gauge exceeds the screened envelope")
            identity = prefix, contact.diameter_mm
            instance = f"{prefix}{index}"
            if identity not in parts:
                part = PartSpec(name="Fixture"+instance, part_no=prefix_no+"-"+instance, title=title,
                                material="AL6061", surface_treatment="无",
                                base=dict(type="extrude", thickness=height,
                                          profile=dict(shape="circle", diameter=contact.diameter_mm)))
                if part.part_no.casefold() == model.part_no.casefold() or part.name.casefold() == model.name.casefold():
                    raise ValueError("gauge name or number conflicts with workpiece")
                parts[identity] = part
            contacts[instance] = key
            components.append(dict(id=instance, source="part:"+parts[identity].name,
                                   place=dict(mode="offset_csys", offset=[*contact.center_mm, z])))
    edges = setup.contacts.edges
    if edges:
        size = edges.size_mm
        block = PartSpec(name="FixtureEdge", part_no=prefix_no+"-Edge", title="侧面接触量规",
                         material="AL6061", surface_treatment="无",
                         base=dict(type="extrude", thickness=size, profile=dict(shape="rect", width=size, height=size)))
        if block.part_no.casefold() == model.part_no.casefold() or block.name.casefold() == model.name.casefold():
            raise ValueError("side gauge conflicts with workpiece")
        parts["Edge"] = block
        for key, offset in edges.offsets(model.bbox).items():
            contacts[key] = key
            components.append(dict(id=key, source="part:"+block.name,
                                   place=dict(mode="offset_csys", offset=offset)))
    arm_sheet = {}
    mounting_sites = []
    if any(p.part_no.casefold() == trial.part_no.casefold() for p in parts.values()):
        raise ValueError("gauge number conflicts with assembly")
    title = "三点支承与侧向定位试装" if edges else "三点支承与压点试装"
    if setup.arm:
        plate, positions = arm_trial(model, setup, trial.arm_number_prefix or trial.part_no)
        if (plate.part_no.casefold() in (model.part_no.casefold(), trial.part_no.casefold())
                or plate.name.casefold() == model.name.casefold()):
            raise ValueError("arm conflicts with workpiece")
        title = "导向压臂闭合试装"
        for i, pos in enumerate(positions, 1):
            components.append(dict(id=f"Arm{i}", source="part:"+plate.name,
                                   place=dict(mode="offset_csys", offset=pos)))
        spec = DrawingSpec(model=plate.name, name=plate.name+"_Detail", sheet="A3", part_left_reserve_mm=25,
                           title_block=dict(Project="FixtureContact", designer="AI", revision=trial.revision,
                                            Quantity=str(len(positions)), QuantityLayout="GBAboveDescription"),
                           notes=["仅核对孔距和闭合位置。", "接口及材料待核，禁止采购和加工。"]).for_ai()
        arm_sheet["arm_drawing"] = spec.planning_payload()
        if setup.arm.mount:
            arm = setup.arm
            seat, detail = seat_trial(arm, trial.part_no, trial.revision, len(positions))
            if seat.part_no.casefold() == model.part_no.casefold() or seat.name.casefold() == model.name.casefold():
                raise ValueError("seat conflicts with workpiece")
            title = "导向压臂与螺纹座试装"
            y = model.bbox.ymin-arm.root_gap_mm-arm.mount_length_mm/2
            for i, (x, _, z) in enumerate(positions, 1):
                components.append(dict(id=f"Seat{i}", source="part:"+seat.name, place=dict(
                    mode="offset_csys", offset=[x, y, z-arm.mount.seat_height_mm])))
                for side in (-1, 1):
                    mounting_sites.append(dict(
                        tap=f"Seat{i}", plate=f"Arm{i}", hole_type="plain", inward=[0, 0, -1],
                        entry_mm=[x, y+side*arm.hole_pitch_mm/2, z],
                        drill_diameter_mm=tap_drill(arm.mount.thread), drill_depth_mm=arm.mount.pilot_depth_mm,
                        clearance_diameter_mm=arm.hole_diameter_mm, web_mm=arm.thickness_mm))
            arm_sheet["seat_drawing"] = detail.planning_payload()
    asm = AssemblySpec(name="FixtureContact", part_no=trial.part_no, title=title, components=components,
                       mounting_sites=mounting_sites)
    drawing = DrawingSpec(model=asm.name, name="FixtureContact_Assembly", sheet="A3", orientation="landscape",
                          views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                          sections="none", bom_table=True, balloons=True, balloon_view="top" if edges else "front",
                          notes=["压臂仅示闭合位，紧固及压头另核。" if setup.arm else "上方为压点量规，下方为支承量规。",
                                 "侧面三挡两推，仅核位置，未含驱动。" if edges else "仅核对接触位置，未含驱动和侧向限位。",
                                 "量规材料为占位，禁止采购及加工。"],
                          title_block=dict(Project=asm.name, revision=trial.revision, designer="AI")).for_ai()
    gauges = _gauge_drawings(parts.values(), asm, trial.revision)
    if setup.arm:
        parts["Arm"] = plate
        if setup.arm.mount:
            parts["Seat"] = seat
    return dict(setup=selected, contacts=contacts, workpiece=trial.workpiece.model_dump(),
                parts=[p.model_dump(mode="json") for p in parts.values()], assembly=asm.model_dump(mode="json"),
                drawing=drawing.planning_payload(), gauge_drawings=gauges, **arm_sheet,
                production_release=False, purchase_authorized=False)
