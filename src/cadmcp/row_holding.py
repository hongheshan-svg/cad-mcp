"""Screen two symmetric friction contacts on each of two opposed horizontal fingers."""
import math
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .learn.tripod import Coordinate, Distance
from .slot_layout import Allowance, Length


Positive = Annotated[float, Field(strict=True, ge=1e-8, le=1e6, allow_inf_nan=False)]


class GripInterface(Strict):
    sha256: Digest
    basis: Label = Field(description="工件表面、污染、指垫材料与试验条件，摩擦下限和允许平均压强依据")
    friction_min: float = Field(strict=True, ge=1e-6, le=5, allow_inf_nan=False)
    mean_limit_mpa: Positive


class HoldingStudy(Strict):
    basis: Label = Field(description="仅刚性水平搬运。确认指垫对称均载、共用件刚性随行、正常与失压停止工况依据")
    pads_sha256: tuple[Digest, Digest]
    products: dict[Label, GripInterface] = Field(min_length=1, max_length=8)
    split_y_mm: Coordinate = Field(description="接板坐标系中将两指接触面各分成两半的 Y 坐标")
    pressure_mpa: tuple[Positive, Positive] = Field(description="抓持工作点的最低和最高供气压力")
    projection_mm: Distance = Field(description="按厂家基准确定的最不利手指伸出长度")
    load_factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False)
    stop_accel_mm_s2: Length = Field(description="失压停止横向减速度绝对值上界")
    hold_seconds: Positive = Field(description="失压至安全卸载所需的保持时间")
    center_error_mm: Allowance = Field(description="工件重心到接触中心的各向偏差上界")
    arm_loss_mm: Allowance = Field(description="接触有效力臂的单侧减小量上界")
    usable_area_fraction: float = Field(strict=True, ge=1e-6, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if self.pressure_mpa[0] > self.pressure_mpa[1]:
            raise ValueError("reversed working pressures")
        return self


class RetainedForce(Strict):
    basis: Label = Field(description="失压瞬间至安全卸载的全时段最低保持力依据，含切换过程")
    minimum_n: Allowance
    seconds: Allowance


class GripRating(Strict):
    model: Label
    basis: Label = Field(description="工作压力区间、有效伸出、全夹持行程的力上下界，含失压时最大力")
    convention: Literal["per_finger", "symmetric_pair_total"]
    pressure_mpa: tuple[Positive, Positive]
    projection_limit_mm: Distance
    stroke_each_mm: Distance
    minimum_n: Positive
    maximum_n: Positive
    retention: RetainedForce | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.minimum_n > self.maximum_n or self.pressure_mpa[0] > self.pressure_mpa[1]:
            raise ValueError("reversed gripper rating limits")
        if self.retention and self.retention.minimum_n > self.maximum_n:
            raise ValueError("maximum force must cover the loss-of-pressure case")
        return self


def split_patch(pieces, split, area):
    """Intersect actual YZ contact faces with each half-plane, retaining holes and reliefs."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.gp import gp_Pln, gp_Ax3, gp_Pnt, gp_Dir

    from .learn.step_pair import _bounds

    boxes = [_bounds(s) for s in pieces]
    lo = [min(b[0][i] for b in boxes)-1 for i in (0, 1)]
    hi = [max(b[1][i] for b in boxes)+1 for i in (0, 1)]
    if not lo[0] < split < hi[0]:
        raise ValueError("split misses contact")
    plane = gp_Pln(gp_Ax3(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1), gp_Dir(1, 0, 0)))
    halves = []
    for left, right in ((lo[0], split), (split, hi[0])):
        rect = BRepBuilderAPI_MakeFace(plane, left, right, lo[1], hi[1]).Face()
        props = GProp_GProps()
        for piece in pieces:
            cut = BRepAlgoAPI_Common(piece, rect)
            if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
                raise ValueError("invalid contact split")
            part = GProp_GProps()
            BRepGProp.SurfaceProperties_s(cut.Shape(), part)
            if part.Mass() > 0:
                props.Add(part)
        center = props.CentreOfMass().Coord()[:2]
        if not math.isclose(props.Mass(), area/2, rel_tol=1e-7) or not all(map(math.isfinite, center)):
            raise ValueError("requires balanced contact halves")
        halves.append(dict(area_mm2=props.Mass(), center_yz_mm=list(center)))
    return halves


def contact_frame(ends, bands):
    """Both sides must share the same pair of tangential load lines."""
    centers = [v["center_yz_mm"] for side in bands for v in side]
    y0, z = centers[0]
    y1 = centers[1][0]
    if y1-y0 <= 1e-7 or any(math.dist(c, (y1 if i%2 else y0, z)) > 1e-7 for i, c in enumerate(centers)):
        raise ValueError("contact centers not aligned")
    return dict(center_mm=[sum(ends)/2, (y0+y1)/2, z], half_x_mm=(ends[1]-ends[0])/2,
                half_y_mm=(y1-y0)/2, bands=bands)


def _demand(spec, interface, frame, masses, gravity, accel):
    # Allocate equal preload across +/-Y halves. The X reaction consumes normal
    # reserve; differential tangential reactions across +/-X and +/-Y carry moments.
    b = frame["half_x_mm"]-spec.arm_loss_mm
    h = frame["half_y_mm"]-spec.arm_loss_mm
    if min(b, h) <= 0:
        return dict(issues=["grip_arm"])
    mass = math.fsum(m for m, _ in masses)
    x, y, z = [math.fsum(m*(abs(c[i]-origin)+spec.center_error_mm) for m, c in masses)
               for i, origin in enumerate(frame["center_mm"])]
    a = accel/1000
    k = spec.load_factor
    fx, fz = k*mass*a, k*mass*gravity
    mx, my, mz = k*y*gravity, k*(x*gravity+z*a), k*y*a
    tangent = math.hypot(mz/b, fz+my/b+mx/h)/2
    required = fx/2 + tangent/interface.friction_min
    return dict(issues=[], mass_upper_kg=mass, load_bound_n=[fx, 0., fz], moment_bound_nmm=[mx, my, mz],
                effective_arms_mm=[b, h], tangential_bound_per_finger_n=tangent,
                required_per_finger_n=required, accel_mm_s2=accel)


def screen_holding(drive, rating, payload, measured, geometry):
    spec = drive.transfer.jaws.holding
    gripper = rating.gripper
    retention = gripper.retention
    scale = .5 if gripper.convention == "symmetric_pair_total" else 1.
    available = scale*gripper.minimum_n
    peak = scale*gripper.maximum_n
    retained = scale*retention.minimum_n if retention else None
    issues = []
    if not gripper.pressure_mpa[0] <= spec.pressure_mpa[0] <= spec.pressure_mpa[1] <= gripper.pressure_mpa[1]:
        issues.append("grip_pressure_range")
    if spec.projection_mm > gripper.projection_limit_mm:
        issues.append("grip_projection")
    if not retention:
        issues.append("grip_retention_unknown")
    elif retention.seconds < spec.hold_seconds:
        issues.append("grip_hold_duration")
    centers = {v["name"]: apply(geometry["product_to_adapter_mm"], v["centroid_mm"]) for v in measured}
    shared = [name for name, item in payload["products"].items() if item["shared"]]
    cases = {}
    for name, grip in geometry["grips"].items():
        if "contact_frame" not in grip or grip["issues"]:
            issues.append("grip_contact_unverified")
            continue
        interface = spec.products[name]
        frame = grip["contact_frame"]
        masses = [(payload["products"][key]["upper_kg"], centers[key]) for key in [name, *shared]]
        case = cases[name] = dict(issues=[])
        if max(grip["stroke_mm"]) > gripper.stroke_each_mm:
            case["issues"].append("grip_stroke")
        states = [("running", rating.acceleration_mm_s2, 0., available),
                  ("air_loss", max(rating.acceleration_mm_s2, spec.stop_accel_mm_s2), 0., retained)]
        if rating.lift:
            states.extend([("lifting", 0., rating.lift.acceleration_mm_s2, available),
                           ("lift_air_loss", 0., rating.lift.worst_accel(), retained)])
        for state, accel, vertical, capacity in states:
            demand = case[state] = _demand(spec, interface, frame, masses,
                                           drive.moments.gravity_m_s2+vertical/1000, accel)
            if rating.lift:
                demand["vertical_accel_mm_s2"] = vertical
            if demand["issues"]:
                case["issues"].extend(demand["issues"])
                continue
            pressure = (peak+demand["load_bound_n"][0]/2)/(min(grip["contact_mm2"])*spec.usable_area_fraction)
            margin = None if capacity is None else capacity-demand["required_per_finger_n"]
            demand.update(available_per_finger_n=capacity, margin_n=margin, mean_bound_mpa=pressure)
            if margin is None:
                demand["issues"].append("grip_retention_unknown")
            elif margin < 0:
                demand["issues"].append("grip_"+state)
                # Hold the other arms, friction and operating point fixed. This is a
                # target contact centroid, not a pad length or a clearance approval.
                fx, _, fz = demand["load_bound_n"]
                mx, my, mz = demand["moment_bound_nmm"]
                b, _ = demand["effective_arms_mm"]
                budget = 2*interface.friction_min*(capacity-fx/2)
                target = None
                if budget > mz/b:
                    spare = math.sqrt(budget**2-(mz/b)**2)-fz-my/b
                    if spare > 0 and mx > 0:
                        target = mx/spare+spec.arm_loss_mm
                demand["minimum_half_y_mm"] = target
            if pressure > interface.mean_limit_mpa:
                demand["issues"].append("grip_mean_pressure")
            case["issues"].extend(demand["issues"])
        case["issues"] = list(dict.fromkeys(case["issues"]))
        issues.extend(case["issues"])
    return dict(issues=list(dict.fromkeys(issues)), rating=gripper.model_dump(mode="json"),
                by_variant=cases, status="hold" if issues else "review_only",
                production_release=False, purchase_authorized=False)
