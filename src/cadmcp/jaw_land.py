"""Size a narrow end land for axial entry past outer ribs on a centred part."""
import math

from pydantic import Field

from .ir.common import Strict
from .learn.step_pair import _bounds, _overlap


class EndLand(Strict):
    width_mm: float = Field(strict=True, gt=0, le=10000, description="居中的窄凸台宽度，沿气爪 Z")
    side_error_mm: float = Field(strict=True, gt=0, le=10000, description="单边 Z 偏差及通道留量之和")
    axial_error_mm: float = Field(strict=True, gt=0, le=10000, description="单边 X 定位及加工误差上界")
    end_gap_mm: float = Field(strict=True, gt=0, le=10000, description="凸台后端离接触面后缘的最少余量")
    relief_gap_mm: float = Field(strict=True, gt=0, le=10000, description="夹持时其余指面至外筋的单侧退让量")
    min_length_mm: float = Field(strict=True, gt=0, le=10000, description="凸台沿 X 的最短可制长度")


def _bands(solid, sign, center, half):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    from .jaw_fit import _each
    from .jaw_pickup import EPS, _face_area

    for item in _each(solid, TopAbs_FACE):
        face = TopoDS.Face(item)
        s = BRepAdaptor_Surface(face)
        if s.GetType() != GeomAbs_Plane:
            continue
        axis = -sign if face.Orientation() == TopAbs_REVERSED else sign
        if math.dist(s.Plane().Axis().Direction().Coord(), (0, axis, 0)) > 1e-10:
            continue
        lo, hi = _bounds(face)
        if sign*lo[1] <= 0 or lo[2] > center-half or hi[2] < center+half:
            continue
        # Require a full rectangular supporting strip, including the
        # transverse placement allowance. A face with a hole is not a strip.
        if abs((hi[0]-lo[0])*(hi[2]-lo[2])-_face_area(face)) > EPS:
            continue
        yield sign*lo[1], lo[0], hi[0]


def _slice(solid, center, half, end):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    lo, hi = _bounds(solid)
    start = gp_Pnt(lo[0]-1, lo[1]-1, center-half)
    clip = BRepPrimAPI_MakeBox(start, gp_Pnt(end, hi[1]+1, center+half)).Shape()
    volume, region = _overlap(solid, clip)
    if volume <= 0:
        raise ValueError("no solid within the land corridor")
    a, b = _bounds(region)
    return max(-a[1], b[1])


def plan_land(req, part, center, start):
    from .jaw_pickup import EPS, _down, _q, _up

    study = req.pickup
    land = study.land
    item, = study.products.values()
    half = land.width_mm/2+land.side_error_mm
    if land.width_mm >= req.width_mm:
        raise ValueError("land must be narrower than the finger")
    lo, hi = _bounds(part)
    outer = max(-lo[1], hi[1])
    transit = _slice(part, center, half, hi[0]+1)
    choices = []
    step = _q(study.increment_mm)
    positive = list(_bands(part, 1, center, half))
    for y, left, right in _bands(part, -1, center, half):
        if y >= outer-EPS:
            continue
        for opposite, u, v in positive:
            if abs(y-opposite) > EPS:
                continue
            a, b = max(left, u), min(right, v)
            if a >= b:
                continue
            usable = _q(b)-_q(start)-_q(land.end_gap_mm)-_q(land.axial_error_mm)
            length = _down(math.floor(usable/step)*step)
            # At both X error limits the leading edge may project beyond
            # the strip. Count only support guaranteed at either limit.
            contact = min(_q(start)+_q(length)-_q(land.axial_error_mm)-_q(a), _q(length))
            if length < land.min_length_mm or contact <= 0:
                continue
            limit = _slice(part, center, half, start+length+land.axial_error_mm)
            if limit > y+EPS:
                continue
            half_zero = _down(math.floor((_q(y)-_q(item.error_mm)-_q(study.reserve_mm))/step)*step)
            height = _up(math.ceil((_q(outer)-_q(y)+_q(land.relief_gap_mm)+_q(item.error_mm))/step)*step)
            clearance = _down(_q(half_zero)+_q(study.travel_mm)-_q(transit)-_q(item.error_mm))
            base_clearance = _down(_q(half_zero)+_q(height)+_q(study.travel_mm)-_q(outer)-_q(item.error_mm))
            area = _down(contact*_q(land.width_mm))
            issues = []
            if area < item.min_area_mm2:
                issues.append("land_area")
            if min(clearance, base_clearance) < study.entry_mm:
                issues.append("axial_entry")
            if half_zero <= 0:
                issues.append("land_window")
            choices.append(dict(issues=issues, contact_y_mm=y, strip_x_mm=[a, b],
                                half_zero_mm=half_zero, height_mm=height, width_mm=land.width_mm,
                                length_mm=length, min_area_mm2=area, corridor_half_mm=transit,
                                land_entry_gap_mm=clearance, backing_entry_gap_mm=base_clearance,
                                required_travel_mm=_up(max(_q(transit), _q(outer)-_q(height))
                                    +_q(item.error_mm)+_q(study.entry_mm)-_q(half_zero))))
    if not choices:
        raise ValueError("no opposed unobstructed rectangular land supports in the pickup pose")
    return max(choices, key=lambda c: (not c["issues"], c["min_area_mm2"], -c["height_mm"]))


def land_part(req, p, hole):
    from .ir import PartSpec

    return PartSpec(
        name="StepJaw", title="窄凸台避筋夹指试件", part_no=req.part_no, material=req.material,
        surface_treatment=req.treatment, parameters=p,
        base=dict(type="extrude", thickness="BaseT+StepIn",
                  profile=dict(shape="rect", width="Length", height="WidthZ")),
        features=[
            dict(feature="boss", name="MountPad", face="top", height="-StepIn",
                 profile=dict(shape="rect", width="Length-Toe", height="WidthZ", center=["Toe/2", 0])),
            dict(feature="boss", name="ContactPad", face="top", height="LandH",
                 profile=dict(shape="rect", width="LandL", height="LandW", center=["(LandL-Length)/2", 0])),
            dict(feature="hole", name="Fix", face="bottom", depth="through", **hole,
                 positions=[["First-Length/2", 0], ["First+Pitch-Length/2", 0]])])
