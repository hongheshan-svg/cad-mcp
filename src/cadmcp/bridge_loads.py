"""Bound the wrench on one radial slide at the centre of its mounting row."""
import math
from fractions import Fraction
from typing import Annotated

from pydantic import Field

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_bridge import drive_shift
from .learn.tripod import Distance
from .product_family import Allowance


Load = Annotated[float, Field(strict=True, gt=0, le=1e12, allow_inf_nan=False)]


class CombinedRating(Strict):
    basis: Label = Field(description="同一孔列中心、轴向和工况下能同时承受的双向六分量范围，禁止拼凑独立峰值")
    forces_N: tuple[Load, Load, Load]
    moments_Nmm: tuple[Load, Load, Load]


class BridgeRoot(Strict):
    basis: Label = Field(description="工件直立直线平移，单指载荷边界和偏差依据。另核冲击、夹紧过程和失压")
    normal_upper_N: Load = Field(description="单指工件接触法向合力上界，已含偏载和动态不平衡，N")
    position_error_mm: Allowance = Field(description="各方向力臂误差上界，含装夹、制造、重心和测量不确定度")
    accessory_arms_mm: tuple[Allowance, Allowance, Allowance] = Field(
        description="相对滑座安装孔列中心的各方向附加件重心绝对力臂上界，含夹指增重和偏差")
    bearing_arm_mm: Distance | None = Field(default=None, description="单排双孔两侧的径向承压有效力臂。双排四孔留空")
    rating: CombinedRating | None = None


def _q(value):
    return Fraction(str(value))


def _up(value):
    return math.ceil(value*10**6)/10**6


def root_loads(model, stock, b, report, grip, loads, row):
    capture = grip.bridge_capture
    request = capture.root
    err = _q(request.position_error_mm)
    if err < max(_q(b.face_error_mm), _q(b.envelope_error_mm)):
        raise ValueError("include the pad and bridge errors in the root load arms")
    span = _q(report["span_mm"])
    shift = _q(drive_shift(report))
    drive_y = shift-span/2
    if b.drive_rows_mm:
        if request.bearing_arm_mm is not None:
            raise ValueError("a four-hole pattern does not take a single-row bearing arm")
    else:
        if request.bearing_arm_mm is None:
            raise ValueError("a single row needs the effective bearing arm")
        arm = _q(request.bearing_arm_mm)
        if arm+err > _q(report["length_mm"])/2+drive_y:
            raise ValueError("bearing reaction outside the inner end of the plate")

    # Local +Z is up on the installed slide. The part export has +Z down.
    thickness, height = _q(b.thickness_mm), _q(stock.height_mm)
    cx, cy, cz = map(_q, capture.mass.center_mm)
    px, py, pz = map(_q, grip.finger.center_mm)
    plate = (abs(cx)+err, abs(cy-drive_y)+err, abs(cz)+err)
    # The two opposite pads need not have the same sign of their local +Y.
    pad = (abs(px)+err, span+abs(py)+err, abs(thickness+height-pz)+err)
    contact = (_q(stock.width_mm)/2+err, abs(span-_q(b.pad_setback_mm))+err, thickness+height+err)
    forces = [Fraction(0)]*3
    moments = [Fraction(0)]*3
    sources = {}

    def add(key, r, f):
        # Component bounds on r cross F, without taking credit for cancellation.
        m = [r[i]*f[j]+r[j]*f[i] for i, j in ((1, 2), (2, 0), (0, 1))]
        sources[key] = dict(arms_mm=list(map(_up, r)), forces_N=list(map(_up, f)), moments_Nmm=list(map(_up, m)))
        for i in range(3):
            forces[i] += f[i]
            moments[i] += m[i]

    normal = _q(request.normal_upper_N)
    floor = _q(loads["minimum_wall_limit_N"])
    if "max_normal_N" in row:
        floor = max(floor, _q(row["max_normal_N"]))
    if normal < floor:
        raise ValueError("root load must include the full upper contact reaction")
    add("contact", contact, (_q(loads["tangent_per_finger_N"]), normal, _q(loads["vertical_per_finger_N"])))
    duty = model.duty
    horizontal = _q(duty.horizontal_accel_mm_s2)/1000
    vertical = _q("9.80665")+_q(duty.vertical_accel_mm_s2)/1000
    for key, arms, mass in (
        ("bridge", plate, report["mass_upper_kg"]), ("pad", pad, grip.finger.mass_kg),
        ("accessory", tuple(map(_q, request.accessory_arms_mm)), grip.accessory_kg),
    ):
        kg = _q(mass)*_q(duty.factor)
        add(key, arms, (kg*horizontal, kg*horizontal, kg*vertical))

    issues = []
    if rating := request.rating:
        for label, actual, allowed in (("F", forces, rating.forces_N), ("M", moments, rating.moments_Nmm)):
            for axis, component, limit in zip("xyz", actual, allowed, strict=True):
                if component > _q(limit):
                    issues.append(label+axis)
    if b.drive_rows_mm:
        # Four equal-stiffness sites on a rigid rectangle. Bound all signs
        # without credit for cancellation. External loads, not bolt tension.
        x, y = _q(b.drive_pitch_mm)/2, _q(b.drive_rows_mm)/2
        polar = 4*(x*x+y*y)
        opening = (forces[2]+moments[0]/y+moments[1]/x)/4
        tx = forces[0]/4+moments[2]*y/polar
        ty = forces[1]/4+moments[2]*x/polar
        square = tx*tx+ty*ty
        ticks = math.isqrt(math.floor(square*10**12))
        shear = (ticks+(ticks*ticks < square*10**12))/10**6
        support = dict(four_sites=dict(opening_per_site_N=_up(opening), shear_per_site_N=shear,
                                       pitch_mm=[b.drive_pitch_mm, b.drive_rows_mm], equal_stiffness=True))
        caution = "四孔按刚性板等刚度估算单点外载上界。不是螺栓拉力。另核预紧散差、接触分离、螺纹和疲劳。"
    else:
        support = dict(bearing_arm_mm=float(arm), pitch_reaction_N=_up(moments[0]/arm))
        caution = "双孔共线，沿孔列轴的倾覆力矩需贴合面传力。反力试算不能替代预紧、分离、疲劳和防滑复核。"
    return dict(basis=request.basis, axes=["tangent", "radial_out", "up"], sources=sources,
                forces_N=list(map(_up, forces)), moments_Nmm=list(map(_up, moments)),
                **support,
                rating=rating.model_dump(mode="json") if rating else None, exceeded=issues,
                status="outside_rating" if issues else "within_box" if rating else "rating_required",
                trial_only=True, strength_verified=False, motion_authorized=False,
                unresolved=[caution])
