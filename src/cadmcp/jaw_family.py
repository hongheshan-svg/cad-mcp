"""Compare a common flat jaw with alternative product groupings on one drive."""
import itertools

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_fit import EPS, JawFit, Size, _area, design_jaws
from .jaw_campaign import JawCampaign, prepare_trials
from .jaw_land import EndLand
from .jaw_pickup import JawPickup, _down, _planes, _q
from .learn.step_pair import _mounted
from .selection_order import screening_only


class LandWidths(Strict):
    stop_mm: Size
    step_mm: Size

    def grid(self, land):
        if not land:
            raise ValueError("a width grid requires a narrow land")
        start, step = _q(land.width_mm), _q(self.step_mm)
        count, rest = divmod(_q(self.stop_mm)-start, step)
        if rest or not 0 <= count < 16:
            raise ValueError("use at most 16 increasing land widths ending on the grid")
        return [float(start+i*step) for i in range(count+1)]


class FingerGroup(Strict):
    products: list[Label] = Field(min_length=1, max_length=8)
    part_no: Label
    assembly_no: Label
    land: EndLand | None = None
    widths: LandWidths | None = Field(None, description="从 land.width_mm 扫描到 stop_mm，按最坏接触面积下界试选")


class CommonJaw(JawFit):
    """Planning only. Keep contact and readback graphs out of the family tool schema."""
    pickup: JawPickup
    contact: None = None
    opening_mm: None = None
    reach_mm: None = None
    observation: None = None
    readback: None = None


class JawFamily(Strict):
    common: CommonJaw = Field(description="同一驱动和安装约束，登记所有产品的取料姿态，先试共用平指")
    axial_error_mm: Size = Field(description="夹指相对工件的 X 单边误差，须含定位和加工偏差")
    side_error_mm: Size = Field(description="夹指相对工件的 Z 单边误差，须含定位和加工偏差")
    alternatives: list[FingerGroup] = Field(min_length=1, max_length=11)

    campaign: JawCampaign | None = None

    @model_validator(mode="after")
    def groups(self):
        q = self.common
        if q.pickup.land or len(q.pickup.products) < 2:
            raise ValueError("register at least two products without prior trial, land or contact")
        if min(q.pickup.overhang_mm, q.pickup.shoulder_clearance_mm) <= self.axial_error_mm:
            raise ValueError("include axial error and positive clearance at both ends")
        numbers = [q.part_no, q.assembly_no]
        seen = {(tuple(sorted(q.pickup.products)), None)}
        count = 1
        for group in self.alternatives:
            keys, land = set(group.products), group.land
            if len(keys) != len(group.products) or not keys <= q.pickup.products.keys():
                raise ValueError("require distinct registered products in each group")
            if land and (len(keys) != 1 or land.side_error_mm < self.side_error_mm
                         or land.axial_error_mm < self.axial_error_mm
                         or land.width_mm >= q.width_mm):
                raise ValueError("a narrow land needs one product and at least the family allowances")
            variants = _variants(group)
            count += len(variants)
            for variant in variants:
                if variant.land and variant.land.width_mm >= q.width_mm:
                    raise ValueError("land must be narrower than the jaw")
                identity = tuple(sorted(keys)), variant.land.model_dump_json() if variant.land else None
                if identity in seen:
                    raise ValueError("duplicate trial for the same product set")
                seen.add(identity)
            numbers.extend((group.part_no, group.assembly_no))
        if len(set(n.casefold() for n in numbers)) != len(numbers):
            raise ValueError("use distinct part and assembly numbers")
        if count > 32:
            raise ValueError("split the study into at most 32 jaw trials")
        if self.campaign:
            parts = {q.part_no: list(q.pickup.products)}
            parts.update({g.part_no: g.products for g in self.alternatives})
            self.campaign.validate_scope(parts, q.pickup.products)
        return self


def _variants(group):
    if not group.widths:
        return [group]
    return [group.model_copy(update=dict(land=group.land.model_copy(update=dict(width_mm=w)), widths=None))
            for w in group.widths.grid(group.land)]


def _flat_bounds(family, report, key, shape):
    """Every possible position of the rectangular toe contains this inner rectangle."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Ax3, gp_Dir, gp_Pln, gp_Pnt

    product = family.common.pickup.products[key]
    solid = _mounted(shape, product.drive_from_product_mm[:3])
    params = report["parameters"]
    center = report["seats_mm"][0][0][2]
    left = report["slider_tip_x_mm"] - report["pickup"]["reach_mm"]
    right = left + params["Toe"] - family.axial_error_mm
    left += family.axial_error_mm
    half = params["WidthZ"]/2 - family.side_error_mm
    if half <= 0 or left >= right:
        return [0., 0.]
    areas = []
    bounds = report["pickup"]["products"][key]["bounds_mm"]
    for sign, edge in zip((-1, 1), bounds, strict=True):
        y = edge[1]
        plane = gp_Pln(gp_Ax3(gp_Pnt(0, y, center), gp_Dir(0, sign, 0), gp_Dir(1, 0, 0)))
        pad = BRepBuilderAPI_MakeFace(plane, left, right, -half, half).Face()
        area = sum(_area(pad, f) for f in _planes(solid, sign, y))
        if area > (right-left)*2*half + EPS:
            raise ValueError("flat support exceeds guaranteed footprint")
        areas.append(_down(_q(area)))
    return areas


def _covers(groups, products):
    """Keep all exact partitions. There are at most 12 candidate sets."""
    feasible = [g for g in groups if g["status"] == "trial_candidate"]
    result = []
    for count in range(1, min(len(products), len(feasible))+1):
        for subset in itertools.combinations(feasible, count):
            keys = [k for group in subset for k in group["products"]]
            if len(keys) == len(products) and set(keys) == set(products):
                result.append([group["part_no"] for group in subset])
    return result


def _trial(family, group, solids, products):
    base = family.common
    data = group.model_dump(mode="json")
    items = {k: base.pickup.products[k] for k in group.products}
    pickup = base.pickup.model_copy(update=dict(products=items, land=group.land))
    req = JawFit.model_validate(dict(base.model_dump(), pickup=pickup, part_no=group.part_no,
                                     assembly_no=group.assembly_no))
    try:
        report = design_jaws(req, solids, products={k: products[k] for k in items})
    except (ValueError, RuntimeError) as exc:
        data.update(status="unresolved", reason=str(exc))
        return data, None
    plan = report["pickup"]
    issues = list(dict.fromkeys(report["issues"] + plan["issues"]))
    data.update(issues=issues, parameters=report["parameters"], support={},
                required_travel_mm=plan["required_travel_mm"])
    if report.get("rules", {}).get("warnings"):
        issues.append("rules_review")
    for key, item in items.items():
        row = plan["products"][key]
        nominal = [s["area_mm2"] for s in row.get("sides", [])]
        support = dict(nominal_mm2=nominal, minimum_mm2=item.min_area_mm2,
                       entry_gap_mm=row["open_gap_lower_mm"])
        data["support"][key] = support
        if group.land:
            bound = [plan["land"]["min_area_mm2"]]*2
        elif len(nominal) == 2:
            bound = _flat_bounds(family, report, key, products[key])
        else:
            issues.append("contact_unverified")
            continue
        support["lower_mm2"] = bound
        if len(nominal) != 2 or any(lo > n+EPS for lo, n in zip(bound, nominal)):
            issues.append("contact_unverified")
        if min(bound) < item.min_area_mm2:
            issues.append("contact_allowance")
    data["issues"] = list(dict.fromkeys(issues))
    if issues or "trial" not in report:
        data["status"] = "held"
        return data, None
    data["status"] = "trial_candidate"
    return data, dict(request=req.model_dump(mode="json"), trial=report["trial"])


def _group(family, group, solids, products):
    if not group.widths:
        return _trial(family, group, solids, products)
    candidates, trace = [], []
    for variant in _variants(group):
        row, trial = _trial(family, variant, solids, products)
        width = variant.land.width_mm
        trace.append(dict(width_mm=width, **{k: row[k] for k in
                         ("status", "issues", "reason", "support", "required_travel_mm") if k in row}))
        if trial:
            support, = row["support"].values()
            rank = (min(support["lower_mm2"]), support["entry_gap_mm"], -row["required_travel_mm"], -width)
            candidates.append((rank, row, trial))
    if not candidates:
        return dict(group.model_dump(mode="json"), status="held", issues=["no_land_width"], width_trials=trace), None
    _, row, trial = max(candidates, key=lambda item: item[0])
    return dict(row, width_trials=trace), trial


@screening_only
def compare_jaws(family, solids, products, *, load_scene=None, load_proxy=None):
    base = family.common
    trials, groups = {}, []
    common = FingerGroup(products=list(base.pickup.products), part_no=base.part_no, assembly_no=base.assembly_no)
    if set(products) != set(common.products):
        raise ValueError("expected every registered product")
    for group in [common, *family.alternatives]:
        data, trial = _group(family, group, solids, products)
        groups.append(data)
        if trial:
            trials[group.part_no] = trial
    covers = _covers(groups, products)
    result = dict(groups=groups, partitions=covers, trials=trials, motion_authorized=False,
                  scope="registered_poses_geometric_screen_only",
                  allowances_mm=dict(axial=family.axial_error_mm, side=family.side_error_mm),
                  unresolved=["分别复验各产品实装夹持、全路径、失压保护、载荷和换错指风险。"])
    if family.campaign:
        result["campaign"] = prepare_trials(family.campaign, result, solids, products, load_scene=load_scene,
                                            load_proxy=load_proxy)
    else:
        result["unresolved"].append("按实际批次、夹指副数、换型停机与安装条件另作成本和工艺比较。")
    return result
