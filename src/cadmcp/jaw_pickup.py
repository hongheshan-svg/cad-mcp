"""Size stepped gripper pads from one or more registered pickup poses."""
from fractions import Fraction
import math
from typing import Annotated

from pydantic import Field

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .jaw_land import EndLand, plan_land
from .learn.step_pair import _bounds, _mounted
from .stepped_joint import _rigid_matrix

Length = Annotated[float, Field(strict=True, ge=.001, le=10000, allow_inf_nan=False)]
Coordinate = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e6, le=1e6)]
Row = tuple[Coordinate, Coordinate, Coordinate, Coordinate]
Pose = tuple[Row, Row, Row, Row]
EPS = 1e-6


class PickupPart(Strict):
    source: RouteExport
    drive_from_product_mm: Pose = Field(description="产品到气爪的刚性变换，名义取料时产品两侧包络中心须在 Y=0")
    error_mm: Length = Field(description="单侧最不利 Y 偏差，含工件、定位、指面和运动误差")
    min_area_mm2: Length = Field(description="每侧名义平面接触净面积下限，仅几何筛选")


class JawPickup(Strict):
    land: EndLand | None = Field(default=None, description="单产品窄凸台。张开后从 +X 侧直线进入，沿 +X 退出")
    basis: Label = Field(description="气爪以导出姿态为起点，向外等量平移。给出产品定位、驱动和工况假设")
    products: dict[Label, PickupPart] = Field(min_length=1, max_length=8)
    travel_mm: Length = Field(description="从 STEP 所示位置向外的单侧可用位移，非一对总行程")
    entry_mm: Length = Field(description="张开时单侧净距要求，不含已计偏差")
    reserve_mm: Length = Field(description="最小件最早达到闭合极限前仍需保留的单侧余程")
    overhang_mm: Length = Field(description="指尖超出产品最远端的余量，含 X 误差")
    shoulder_clearance_mm: Length = Field(description="产品近端与指根台阶的最小 X 距离，含 X 误差")
    min_tip_mm: Length = Field(description="最小指尖厚度，须另核受力")
    increment_mm: Length = Field(description="单侧尺寸向安全侧取整的步距")


def _q(value):
    return Fraction(str(value))


def _up(value):
    return math.ceil(value*10**6)/10**6


def _down(value):
    return math.floor(value*10**6)/10**6


def size_pickup(req, tip, products, *, center):
    pickup = req.pickup
    if set(products) != set(pickup.products):
        raise ValueError("expected all registered products")
    rows, issues = {}, []
    smallest, largest, reach = [], [], []
    for key, item in pickup.products.items():
        part = _mounted(products[key], _rigid_matrix(item.drive_from_product_mm)[:3])
        lo, hi = _bounds(part)
        if abs(lo[1]+hi[1]) > EPS:
            raise ValueError("centre product Y extents at the declared pickup pose")
        error = _q(item.error_mm)
        lower = min(-_q(lo[1]), _q(hi[1]))-error
        upper = max(-_q(lo[1]), _q(hi[1]))+error
        smallest.append(lower)
        largest.append(upper)
        reach.append(_q(tip)-_q(lo[0])+_q(pickup.overhang_mm))
        clearance = _q(tip)-_q(req.shoulder_gap_mm)-_q(hi[0])
        if clearance < _q(pickup.shoulder_clearance_mm):
            issues.append("product_shoulder")
        rows[key] = dict(bounds_mm=[lo, hi], shoulder_clearance_mm=_down(clearance),
                         half_width_limits_mm=[_down(lower), _up(upper)])
    # Use exact decimal arithmetic for the design grid. Check the rounded
    # model faces again in check_pickup before returning any CAD jobs.
    step = _q(pickup.increment_mm)
    half = math.floor((min(smallest)-_q(pickup.reserve_mm))/step)*step
    full = math.ceil(max(reach)/step)*step
    required = max(largest)+_q(pickup.entry_mm)-half
    if half <= 0 or full <= 0:
        issues.append("product_window")
    variant = {}
    if pickup.land:
        if len(products) != 1:
            raise ValueError("plan an end land for exactly one registered product")
        land = plan_land(req, part, center, tip-_up(full))
        variant["land"] = land
        issues.extend(land["issues"])
        half = _q(land["half_zero_mm"])
        required = _q(land["required_travel_mm"])
    if required > _q(pickup.travel_mm):
        issues.append("stroke")
    for key, item in rows.items():
        low, high = map(_q, item["half_width_limits_mm"])
        if pickup.land:
            y = _q(land["contact_y_mm"])
            err = _q(pickup.products[key].error_mm)
            low, high = y-err, y+err
            item["half_width_limits_mm"] = [_down(low), _up(high)]
        item["contact_from_export_mm"] = [_down(low-half), _up(high-half)]
        item["open_gap_lower_mm"] = _down(half+_q(pickup.travel_mm)-high)
        if pickup.land:
            item["open_gap_lower_mm"] = min(item["open_gap_lower_mm"], land["land_entry_gap_mm"],
                                             land["backing_entry_gap_mm"])
    return dict(**variant, source=pickup.model_dump(mode="json"), products=rows, issues=issues,
                reach_mm=_up(full), opening_mm=_down(2*half),
                required_travel_mm=_up(required), open_span_mm=_down(2*(half+_q(pickup.travel_mm))),
                static_assembly_includes_product=False, motion_authorized=False,
                scope=("axial_entry_and_first_contact" if pickup.land
                       else "nominal_outward_translation_and_first_contact"))


def _sweep(moving, fixed, sign, travel):
    """Distance is 1-Lipschitz under pure translation. Certify whole intervals."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    queue = [(0., travel)]
    count, lower = 0, math.inf
    while queue and count < 127:
        left, right = queue.pop()
        mid = (left+right)/2
        moved = _mounted(moving, translate(0, sign*mid, 0)[:3])
        d = BRepExtrema_DistShapeShape(moved, fixed)
        count += 1
        if not d.IsDone() or not d.NbSolution() or not math.isfinite(d.Value()):
            raise ValueError("indeterminate slide separation")
        if d.InnerSolution() or d.Value() <= EPS:
            return dict(clear=False, at_mm=mid, checks=count)
        bound = d.Value()-(right-left)/2
        if bound > EPS:
            lower = min(lower, bound)
        else:
            queue.extend(((left, mid), (mid, right)))
    if queue:
        return dict(clear=False, unresolved_intervals=len(queue), checks=count)
    return dict(clear=True, gap_lower_mm=math.floor((lower-EPS)*1e6)/1e6, checks=count)


def _planes(shape, sign, y):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    from .jaw_fit import _each

    for item in _each(shape, TopAbs_FACE):
        face = TopoDS.Face(item)
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        direction = -sign if face.Orientation() == TopAbs_REVERSED else sign
        plane = surface.Plane()
        if (math.dist(plane.Axis().Direction().Coord(), (0, direction, 0)) <= 1e-9
                and abs(plane.Location().Y()-y) <= EPS):
            yield face


def _face_area(face):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(face, props)
    area = props.Mass()
    if not math.isfinite(area) or area <= 0:
        raise ValueError("invalid product support face area")
    return area


def check_pickup(req, report, solids, pair, fingers, products):
    """Separate empty stroke and a centred approach to each first contact."""
    from .jaw_fit import _area

    pickup = req.pickup
    plan = report["pickup"]
    issues = plan["issues"]
    p = report["parameters"]
    body, = [s for i, s in enumerate(solids) if i not in {k for k, _, _ in pair}]
    plan["empty_travel"] = []
    for sign, (index, _, rims), finger in zip((-1, 1), pair, fingers, strict=True):
        slider = solids[index]
        path = dict(side=sign, slider=_sweep(slider, body, sign, pickup.travel_mm),
                    finger=_sweep(finger, body, sign, pickup.travel_mm))
        # The two moving groups only separate. Parts rigidly fixed to one
        # slider keep the relative pose already verified at the datum.
        path["half_space"] = min(sign*v[1] for s in (slider, finger) for v in _bounds(s)) >= 0
        if not (path["half_space"] and path["slider"]["clear"] and path["finger"]["clear"]):
            issues.append("empty_travel")
        plan["empty_travel"].append(path)
        face = sign*rims[0][1]-p["StepIn"]
        for key, item in pickup.products.items():
            row = plan["products"][key]
            part = _mounted(products[key], _rigid_matrix(item.drive_from_product_mm)[:3])
            lo, hi = row["bounds_mm"]
            # Entire product must lie in the toe region. All other solids
            # stay on the far side of the product's X envelope throughout.
            separation = min(_bounds(s)[0][0] for s in (slider, body))-hi[0]
            shoulder = report["slider_tip_x_mm"]-plan["reach_mm"]+p["Toe"]-hi[0]
            if (separation <= EPS or shoulder < pickup.shoulder_clearance_mm-EPS
                    or lo[0]-(report["slider_tip_x_mm"]-plan["reach_mm"]) < pickup.overhang_mm-EPS):
                issues.append("product_span")
            edge = hi[1] if sign > 0 else lo[1]
            if pickup.land:
                edge = sign*plan["land"]["contact_y_mm"]
            contact = sign*edge-face+p.get("LandH", 0)
            gap = pickup.travel_mm-contact-item.error_mm
            if pickup.land:
                land = plan["land"]
                relief = face+contact-max(-lo[1], hi[1])-item.error_mm
                if relief < pickup.land.relief_gap_mm-EPS:
                    issues.append("rib_clearance")
                if min(land["land_entry_gap_mm"], land["backing_entry_gap_mm"]) < pickup.entry_mm:
                    issues.append("axial_entry")
            if contact-item.error_mm < pickup.reserve_mm-EPS or gap < pickup.entry_mm-EPS:
                issues.append("actual_stroke")
            moved = _mounted(finger, translate(0, sign*contact, 0)[:3])
            if pickup.land:
                from .learn.step_pair import _common
                if _common(part, moved) > EPS:
                    issues.append("land_interference")
            faces = list(_planes(part, sign, edge))
            pads = list(_planes(moved, -sign, edge))
            patches = [_area(a, b) for a in faces for b in pads]
            area = sum(patches)
            # Even an infinite flat pad at this orientation cannot engage
            # more than the externally supporting planes of the part.
            ceiling = sum(_face_area(a) for a in faces)
            if area > ceiling+EPS:
                raise ValueError("projected patch area exceeds the supporting faces")
            row.setdefault("sides", []).append(dict(
                side=sign, contact_at_mm=contact, open_gap_lower_mm=gap,
                area_mm2=area, patches_mm2=[s for s in patches if s > EPS],
                flat_limit_mm2=ceiling, area_deficit_mm2=max(0., item.min_area_mm2-area),
                flat_limit_insufficient=ceiling < item.min_area_mm2))
            if pickup.land:
                side = row["sides"][-1]
                side["strip_area_mm2"] = side.pop("flat_limit_mm2")
                side.pop("flat_limit_insufficient")
                side["rib_gap_lower_mm"] = relief
                side["local_open_gap_lower_mm"] = gap
                side["open_gap_lower_mm"] = min(gap, land["land_entry_gap_mm"], land["backing_entry_gap_mm"])
            if area < item.min_area_mm2:
                issues.append("contact_area")
    issues[:] = list(dict.fromkeys(issues))
    if issues:
        report["issues"].append("pickup")
