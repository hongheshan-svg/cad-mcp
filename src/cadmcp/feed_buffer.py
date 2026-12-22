"""Batch refill sizing from process routes and registered product solids."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from typing import Annotated

from pydantic import Field, StrictInt

from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.step_pair import _bounds, _volume
from .learn.tripod import Distance, SupportVariant, load_registered_parts
from .materials import density
from .product_family import Allowance, _candidates
from .rules import check_part, summarize
from .selection_order import Priorities, shortlist

_Positive = Annotated[StrictInt, Field(gt=0, le=86_400_000)]
_Natural = Annotated[StrictInt, Field(ge=0, le=86_400_000)]
_Fraction = Annotated[float, Field(strict=True, ge=1e-6, le=1)]


class Charge(SupportVariant):
    operation_anchor: Label = Field(description="各条工艺路线共同经过的上料步骤，同一锚点的不同产品为换批替代件")
    basis: Label = Field(description="工艺坐标、单件质量上限、体积偏差、损耗和散装试验依据")
    pieces_per_cycle: _Positive
    usable_fraction: _Fraction = Field(description="投入后能实际供出的件数比例下界，含坏件及滞留")
    fill_fraction: _Fraction = Field(description="按产品实体体积与有效散装空间之比给出装填率下界")
    extra_volume_mm3: Allowance
    piece_upper_g: Distance


class BoreSeries(Strict):
    basis: Label = Field(description="允许加大内径的毛坯范围、计价依据及本范围内风险和制造安装等级不变的依据")
    pitch_mm: float = Field(strict=True, ge=0.001, le=10000, allow_inf_nan=False)
    increments: Annotated[StrictInt, Field(ge=1, le=64)]
    extra_per_increment_minor: _Natural = Field(description="每增大一档内径，单只增加的固定成本")


class CupTolerance(Strict):
    basis: Label = Field(description="内外圆和端面包络依据。尺寸取双向偏差绝对值，含形状和测量误差")
    bore_mm: Distance
    outside_mm: Distance
    height_mm: Distance
    depth_mm: Distance
    eccentricity_mm: Allowance = Field(description="内外圆轴线在全深范围内最大径向偏移")
    outside_limit_mm: Distance = Field(description="仅预扣装配间隙的实物直径上限")
    height_limit_mm: Distance = Field(description="仅预扣装配间隙的实物总高上限")


class CupStock(Strict):
    basis: Label = Field(description="本档允许保持内径、内深加厚的工艺、成本和风险等级依据")
    pitch_mm: float = Field(strict=True, ge=0.001, le=10000, allow_inf_nan=False)
    wall_steps: Annotated[StrictInt, Field(ge=0, le=128)]
    floor_steps: Annotated[StrictInt, Field(ge=0, le=128)]
    per_wall_step_minor: _Natural
    per_floor_step_minor: _Natural


class Vessel(Strict):
    basis: Label
    bore_mm: Distance
    wall_mm: Distance
    floor_mm: Distance
    max_depth_mm: Distance
    risk: _Natural
    fixed_minor: _Natural
    per_mm_minor: _Natural = Field(description="每毫米总高的变动成本，单筒按最小币种单位向上取整")
    manufacturing: _Natural
    installation: _Natural
    series: BoreSeries | None = None
    stock: CupStock | None = None


class BufferExport(Strict):
    file: Label
    sha256: Digest
    code: Label


class BufferStudy(Strict):
    basis: Label = Field(description="按批次切换，每道上料一个独立同型圆筒，定数装料，无混装。说明最快节拍、补料延时和公差依据")
    part_no: Label
    material: Label
    surface_treatment: Label
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    count_anchor: Label | None = None
    fastest_ms: _Positive
    refill_delay_ms: _Natural = Field(description="储料时长之外另计的最坏补料响应时间")
    reserve_cycles: _Natural
    products: dict[Label, Charge] = Field(min_length=1, max_length=32)
    recipes: dict[Label, Annotated[list[Label], Field(min_length=1, max_length=32)]] = Field(min_length=1, max_length=32)
    vessels: dict[Label, Vessel] = Field(min_length=1, max_length=32)
    depth_step_mm: Distance
    bore_loss_mm: Allowance
    depth_loss_mm: Allowance
    min_wall_mm: Distance
    min_floor_mm: Distance
    wall_loss_mm: Allowance = Field(description="外径、内径及偏心对最薄侧壁的合计减量")
    floor_loss_mm: Allowance = Field(description="总高与内腔深度对最薄筒底的合计减量")
    headspace_mm: Distance
    dead_volume_mm3: float = Field(strict=True, ge=0, le=1e12, allow_inf_nan=False)
    admission_gap_mm: Distance
    max_outer_mm: Distance = Field(description="已预扣外径正偏差和安装间隙的名义外径上限")
    max_height_mm: Distance = Field(description="已预扣总高正偏差和安装间隙的名义总高上限")
    max_loaded_g: _Positive
    tare_allowance_g: Allowance = Field(description="另加空筒质量裕量。有尺寸包络时仅计密度波动等未覆盖因素")
    tolerance: CupTolerance | None = None
    existing: BufferExport | None = Field(default=None, description="旧筒的原坐标系 STEP 及原型编号，核对容量用")
    built: BufferExport | None = None


def _d(x):
    return Decimal(str(x))


def _up(x):
    return int(x.to_integral_value(rounding=ROUND_CEILING))


def _demand(report, study, geometry):
    diagram = report.get("flow_diagram")
    if diagram and diagram.get("matches_explicit_topology") is False:
        raise ValueError("resolve process diagram and scenario differences before sizing buffers")
    window = report.get("feed_window")
    if not window or _d(study.fastest_ms) > _d(window["cycle_limit_s"])*1000:
        raise ValueError("require a bound feed window and fastest cycle no slower than the line limit")
    counts = _candidates(report["paragraphs"])["count_anchor"]
    anchor = study.count_anchor
    if anchor or counts:
        if not anchor and len(counts) == 1:
            anchor, = counts
        if counts.get(anchor) != len(study.recipes):
            raise ValueError("confirm one recipe per declared product variant")
    routes = {s["name"] for s in report["scenarios"]}
    actions = {a["anchor"]: a for a in report["operations"]}
    stations = {v.operation_anchor for v in study.products.values()}
    if not routes or not stations <= actions.keys() or any(set(actions[k]["routes"]) != routes for k in stations):
        raise ValueError("buffer feeds must be common to every routed scenario")
    if len({v.sha256 for v in study.products.values()}) != len(study.products):
        raise ValueError("reuse one product key for copies of the same solid")
    used, signatures = set(), set()
    for keys in study.recipes.values():
        if (not set(keys) <= study.products.keys() or len(keys) != len(stations)
                or {study.products[k].operation_anchor for k in keys} != stations
                or frozenset(keys) in signatures):
            raise ValueError("each distinct batch must supply exactly one product per feed")
        used.update(keys)
        signatures.add(frozenset(keys))
    if used != study.products.keys():
        raise ValueError("orphan buffer product")
    duration = _d(window["min_buffer_minutes"])*60_000 + study.refill_delay_ms
    cycles = _up(duration / study.fastest_ms) + study.reserve_cycles
    rows = {}
    for name, charge in study.products.items():
        g = geometry[name]
        net = cycles*charge.pieces_per_cycle
        count = _up(_d(net)/_d(charge.usable_fraction))
        bulk = (_d(g["volume_mm3"])+_d(charge.extra_volume_mm3))/_d(charge.fill_fraction)
        rows[name] = dict(**g, operation=actions[charge.operation_anchor]["action"], anchor=charge.operation_anchor,
                          net=net, charge=count, pieces_per_cycle=charge.pieces_per_cycle,
                          usable_fraction=charge.usable_fraction, fill_fraction=charge.fill_fraction,
                          bulk_mm3_per_piece=float(bulk),
                          required_litres=float(bulk*count/1_000_000), load_g=float(_d(charge.piece_upper_g)*count),
                          basis=charge.basis)
    return rows, dict(cycles=cycles, minimum_at_limit=window["minimum_cycles_at_limit"], count_anchor=anchor,
                      vessels_required=len(stations), recipes=study.recipes, simultaneous_mixing=False)


def _losses(study):
    bore, depth, wall, floor = map(_d, (study.bore_loss_mm, study.depth_loss_mm,
                                       study.wall_loss_mm, study.floor_loss_mm))
    if t := study.tolerance:
        bore = max(bore, _d(t.bore_mm))
        depth = max(depth, _d(t.depth_mm))
        wall = max(wall, (_d(t.outside_mm)+_d(t.bore_mm))/2+_d(t.eccentricity_mm))
        floor = max(floor, _d(t.height_mm)+_d(t.depth_mm))
    return bore, depth, wall, floor


def _thicker(base, w, f):
    stock = base.stock
    pitch = _d(stock.pitch_mm)
    return Vessel.model_validate(dict(
        base.model_dump(), stock=None, series=None, basis=base.basis+" / "+stock.basis,
        wall_mm=float(_d(base.wall_mm)+w*pitch), floor_mm=float(_d(base.floor_mm)+f*pitch),
        fixed_minor=base.fixed_minor+w*stock.per_wall_step_minor+f*stock.per_floor_step_minor))


def _existing_vessel(code, options):
    if code in options:
        return options[code]
    # A revised tolerance can change today's optimum. Recover the previous
    # approved stock steps solely to verify the old solid, never to rank it.
    import re

    match = re.fullmatch(r"(.+)\+W(0|[1-9][0-9]{0,2})F(0|[1-9][0-9]{0,2})", code)
    if match and (base := options.get(match[1])) and (stock := base.stock):
        w, f = int(match[2]), int(match[3])
        if (w or f) and w <= stock.wall_steps and f <= stock.floor_steps:
            return _thicker(base, w, f)
    raise ValueError("identify the existing buffer prototype")


def _options(study):
    options = dict(study.vessels)
    for code, base in study.vessels.items():
        series = base.series
        if not series:
            continue
        if len(options)+series.increments > 128:
            raise ValueError("at most 128 buffer options including expanded series")
        for index in range(1, series.increments+1):
            name = f"{code}+{index}"
            if name in options:
                raise ValueError("ambiguous buffer series code")
            bore = _d(base.bore_mm) + index*_d(series.pitch_mm)
            options[name] = Vessel.model_validate(dict(
                base.model_dump(), bore_mm=float(bore), series=None,
                basis=base.basis+" / "+series.basis,
                fixed_minor=base.fixed_minor+index*series.extra_per_increment_minor))
    # At one fixed bore, increasing either thickness only increases the
    # envelope and mass. Price the least feasible combination on the stock grid.
    _, _, wall, floor = _losses(study)
    for code, base in list(options.items()):
        stock = base.stock
        if not stock:
            continue
        pitch = _d(stock.pitch_mm)
        w = max(0, _up((_d(study.min_wall_mm)+wall-_d(base.wall_mm))/pitch))
        f = max(0, _up((_d(study.min_floor_mm)+floor-_d(base.floor_mm))/pitch))
        if not (w or f) or w > stock.wall_steps or f > stock.floor_steps:
            continue
        name = f"{code}+W{w}F{f}"
        if name in options:
            raise ValueError("ambiguous buffer stock code")
        if len(options) >= 128:
            raise ValueError("at most 128 buffer options including adjusted stock")
        options[name] = _thicker(base, w, f)
    return options


def _screen(study, vessel, rows, quantity, *, fixed_depth=None):
    issues = []
    bore_loss, depth_loss, wall_loss, floor_loss = _losses(study)
    bore = _d(vessel.bore_mm)-bore_loss
    outside = _d(vessel.bore_mm) + 2*_d(vessel.wall_mm)
    result = dict(issues=issues, basis=vessel.basis, bore_mm=vessel.bore_mm, outside_mm=float(outside), charges={})
    if bore <= 0:
        issues.append("no_clear_opening")
        return result
    wall = _d(vessel.wall_mm)-wall_loss
    floor = _d(vessel.floor_mm)-floor_loss
    if wall < _d(study.min_wall_mm):
        issues.append("side_wall")
    if floor < _d(study.min_floor_mm):
        issues.append("floor")
    if outside > _d(study.max_outer_mm):
        issues.append("outside")
    # Slightly lower area for capacity and upper area for tare.
    area = Decimal("3.141592653589793")*bore*bore/4
    loss = _d(study.headspace_mm)+depth_loss
    dead = _d(study.dead_volume_mm3)
    limits = {}
    for name, row in rows.items():
        part = study.products[name]
        bulk = (_d(row["volume_mm3"])+_d(part.extra_volume_mm3))/_d(part.fill_fraction)
        x, y, z = map(_d, row["size_mm"])
        entry = (x*x+y*y).sqrt()+2*_d(study.admission_gap_mm)
        if entry >= bore:
            issues.append("opening:"+name)
        limits[name] = (bulk, max((row["charge"]*bulk+dead)/area, z+2*_d(study.admission_gap_mm))+loss)
    critical = max(limits, key=lambda name: limits[name][1])
    step = _d(study.depth_step_mm)
    minimum = step*_up(limits[critical][1]/step)
    depth = minimum if fixed_depth is None else _d(fixed_depth)
    total = depth+_d(vessel.floor_mm)
    if depth > _d(vessel.max_depth_mm) or total > _d(study.max_height_mm):
        issues.append("height")
    space = max(Decimal(0), area*(depth-loss)-dead)
    max_out, max_height, min_bore, min_depth = outside, total, _d(vessel.bore_mm), depth
    if t := study.tolerance:
        max_out += _d(t.outside_mm)
        max_height += _d(t.height_mm)
        min_bore, min_depth = bore, max(Decimal(0), depth-depth_loss)
        radial = (_d(t.outside_limit_mm)-max_out)/2
        axial = _d(t.height_limit_mm)-max_height
        if radial < 0:
            issues.append("outside_limit")
        if axial < 0:
            issues.append("height_limit")
        result["envelope"] = dict(
            basis=t.basis, min_bore_mm=float(min_bore), min_depth_mm=float(min_depth),
            max_outside_mm=float(max_out), max_height_mm=float(max_height),
            radial_margin_mm=float(radial), height_margin_mm=float(axial),
            min_wall_mm=float(wall), min_floor_mm=float(floor),
            wall_margin_mm=float(wall-_d(study.min_wall_mm)), floor_margin_mm=float(floor-_d(study.min_floor_mm)))
    volume = Decimal("3.141592653589794")/4*(max_out**2*max_height-min_bore**2*min_depth)
    tare = volume*density(study.material)/1_000_000 + _d(study.tare_allowance_g)
    for name, (bulk, need) in limits.items():
        capacity = int((space/bulk).to_integral_value(rounding=ROUND_FLOOR))
        loaded = tare+_d(study.products[name].piece_upper_g)*rows[name]["charge"]
        if capacity < rows[name]["charge"]:
            issues.append("capacity:"+name)
        if loaded > study.max_loaded_g:
            issues.append("loaded_mass:"+name)
        item = study.products[name]
        weight_limit = max(0, int((_d(study.max_loaded_g)-tare)//_d(item.piece_upper_g)))
        count_limit = min(capacity, weight_limit)
        if depth < need and capacity >= rows[name]["charge"]:
            issues.append("entry_height:"+name)
        solids = (_d(rows[name]["volume_mm3"])+_d(item.extra_volume_mm3))*rows[name]["charge"]
        protected = int(count_limit*_d(item.usable_fraction))//item.pieces_per_cycle
        cycles = rows[name]["net"]//item.pieces_per_cycle
        result["charges"][name] = dict(
            depth_required_mm=float(need), space_limit_pcs=capacity, loaded_g=float(loaded),
            spare_space_pcs=capacity-rows[name]["charge"], mass_limit_pcs=weight_limit,
            min_fill_fraction=_up(solids*1_000_000/space)/1_000_000 if space else None,
            limiting_count=count_limit, shortfall_pcs=max(0, rows[name]["charge"]-count_limit),
            cycles_at_limit=protected, extra_cycles=protected-cycles,
            buffer_ms_at_limit=max(0, (protected-study.reserve_cycles)*study.fastest_ms-study.refill_delay_ms))
    cost = quantity*(vessel.fixed_minor+_up(vessel.per_mm_minor*total))
    result.update(critical=critical, depth_mm=float(depth), min_rounded_depth_mm=float(minimum),
                  height_mm=float(total), tare_budget_g=float(tare),
                  available_litres=float(space/1_000_000), total_cost_minor=cost)
    return result


def _vessel_job(line, study, vessel, layout, quantity):
    name = "BufferCupResize" if study.existing else "BufferCup"
    part = PartSpec(name=name, part_no=study.part_no, title="备料容积试验筒",
                    material=study.material, surface_treatment=study.surface_treatment,
                    parameters=dict(Bore=vessel.bore_mm, Wall=vessel.wall_mm, FloorT=vessel.floor_mm,
                                    Depth=layout["depth_mm"]),
                    base=dict(type="extrude", thickness="Depth+FloorT",
                              profile=dict(shape="circle", diameter="Bore+2*Wall")),
                    features=[dict(feature="pocket", face="top", name="Cavity", depth="Depth",
                                   profile=dict(shape="circle", diameter="Bore"))])
    checks = summarize(check_part(resolve_part(part)))
    notes = ["仅作静态装填试验，禁止投产。", "分料定数装入，不混装。",
             f"料面距口沿至少{study.headspace_mm:g} mm。", "清洁去毛刺，接触相容性待核。"]
    if t := study.tolerance:
        def mm(x):
            return format(_d(x).normalize(), "f")

        notes.extend([f"外径±{mm(t.outside_mm)}，内径±{mm(t.bore_mm)} mm。",
                      f"总高±{mm(t.height_mm)}，腔深±{mm(t.depth_mm)} mm。",
                      f"全深轴线偏移不大于{mm(t.eccentricity_mm)} mm。",
                      f"壁厚至少{mm(study.min_wall_mm)}，底厚至少{mm(study.min_floor_mm)} mm。"])
    drawing = DrawingSpec(model=part.name, sheet="A3", part_left_reserve_mm=32,
                          views=[dict(type=t) for t in ("front", "top", "left", "iso")],
                          sections=[dict(kind="full", view="front", through=["Cavity"])],
                          title_block=dict(Project=line.project, revision=line.revision, designer="AI",
                                           Quantity=str(quantity), QuantityLayout="GBAboveDescription"),
                          notes=notes).for_ai()
    return checks, dict(part=part.model_dump(mode="json"), drawing=drawing.planning_payload())


def _check_export(body, vessel, layout):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .learn.step_sections import _compare_solid

    blank = BRepPrimAPI_MakeCylinder(layout["outside_mm"]/2, layout["height_mm"]).Solid()
    axis = gp_Ax2(gp_Pnt(0, 0, vessel.floor_mm), gp_Dir(0, 0, 1))
    bore = BRepPrimAPI_MakeCylinder(axis, vessel.bore_mm/2, layout["depth_mm"]+1).Solid()
    return _compare_solid(body, BRepAlgoAPI_Cut(blank, bore).Shape())


def _read_cup(path, ref):
    entry = SupportVariant(file=ref.file, sha256=ref.sha256,
                           transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    (solid,), _ = load_registered_parts([path], [entry])
    return solid


def _existing(study, path, options, rows, quantity):
    ref = study.existing
    if not path:
        raise ValueError("identify the existing buffer prototype")
    vessel = _existing_vessel(ref.code, options)
    body = _read_cup(path, ref)
    lo, hi = _bounds(body)
    # A depth inferred from the envelope alone cannot identify the cavity.
    # Rebuild the complete candidate in the original frame before using it.
    depth = round(hi[2]-lo[2]-vessel.floor_mm, 6)
    if not 0 < depth <= 10000:
        raise ValueError("invalid existing buffer depth")
    result = _screen(study, vessel, rows, quantity, fixed_depth=depth)
    if "depth_mm" not in result:
        raise ValueError("invalid existing buffer opening")
    proof = _check_export(body, vessel, result)
    if not proof["matched"]:
        raise ValueError("existing buffer does not match prototype and cavity")
    result.pop("total_cost_minor")
    result.update(code=ref.code, risk=vessel.risk, sha256=ref.sha256, export=proof, within_limits=not result["issues"])
    return result


def plan_buffer(line, report, study, paths, built_path=None, existing_path=None):
    bodies, units = load_registered_parts(paths, list(study.products.values()))
    geometry = {}
    for key, body, binding in zip(study.products, bodies, units, strict=True):
        lo, hi = _bounds(body)
        size = [b-a for a, b in zip(lo, hi, strict=True)]
        volume = _volume(body)
        if not all(0 < x <= 10000 for x in size) or not 0 < volume <= math.prod(size)+1e-6:
            raise ValueError("invalid buffer product geometry")
        geometry[key] = dict(volume_mm3=volume, size_mm=size, units=binding, sha256=study.products[key].sha256)
    rows, demand = _demand(report, study, geometry)
    quantity = demand["vessels_required"]
    trials, scores = {}, {}
    options = _options(study)
    existing = _existing(study, existing_path, options, rows, quantity) if study.existing else None
    for code, vessel in options.items():
        option = trials[code] = _screen(study, vessel, rows, quantity)
        if not option["issues"]:
            extra = min(c["extra_cycles"] for c in option["charges"].values())
            option.update(extra_cycles_at_limit=extra, extra_time_ms_at_limit=extra*study.fastest_ms)
            scores[code] = Priorities(vessel.risk, option["total_cost_minor"], vessel.manufacturing, vessel.installation)
    comparison = shortlist(scores, cost_field="total_cost_minor")
    result = dict(status="unresolved", process_sha256=line.process_sha256, window=report["feed_window"],
                  charges=rows, demand=demand, fastest_ms=study.fastest_ms, refill_delay_ms=study.refill_delay_ms,
                  reserve_cycles=study.reserve_cycles, proposals=trials, comparison=comparison, basis=study.basis,
                  currency=study.currency, jobs=[], selected=None, feeder_quantity_verified=False,
                  native_executed=False, production_release=False, purchase_authorized=False,
                  unresolved=[*report["unresolved"], "逐款实测装填、滞留、承载和出料稳定性，核实补料响应、混料风险及取放空间"])
    if existing:
        result["existing"] = existing
        existing["lower_risk_alternatives"] = [
            name for name in scores if options[name].risk < existing["risk"]]
        if existing["within_limits"] and not existing["lower_risk_alternatives"] and not study.built:
            result.update(status="reuse_for_review", selected=existing["code"])
            return result
    if comparison["status"] != "preferred_for_review":
        if study.built:
            raise ValueError("no unique buffer trial for comparison")
        return result
    code, = comparison["preferred"]
    vessel, layout = options[code], trials[code]
    checks, job = _vessel_job(line, study, vessel, layout, quantity)
    result["checks"] = checks
    if not checks["passed"]:
        return result
    if study.built:
        if not built_path or study.built.code != code:
            raise ValueError("buffer export does not identify the selected trial")
        solid = _read_cup(built_path, study.built)
        proof = result["export"] = _check_export(solid, vessel, layout)
        if not proof["matched"]:
            result["unresolved"].append("回读与名义筒体或内腔不一致")
            return result
    result.update(status="trial", selected=code, jobs=[job])
    return result
