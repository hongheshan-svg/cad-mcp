"""Screen two end tabs using a control slot and a narrower sorting slot."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import _face_area, _q
from .learn.step_pair import _bounds, _common, _mounted, _read
from .learn.step_sections import _compare_solid
from .rules import check_part, summarize
from .slot_layout import Allowance, Length


class TabSample(Strict):
    part_no: Label
    source: RouteExport
    width_error_mm: Length = Field(description="有效测量带内凸台全宽的双向总偏差界，含形状、处理、磨损与测量不确定度")


class TabGauge(Strict):
    basis: Label
    samples: tuple[TabSample, TabSample]
    part_no: Label
    revision: Label
    material: Label
    treatment: Label
    slot_error_mm: Length = Field(description="量槽全宽双向总偏差，含加工、检定及环境变化")
    wear_mm: Allowance = Field(description="检定周期内允许的槽全宽增量")
    lateral_mm: Allowance = Field(description="导向插入时单侧横向偏差上界，含偏斜、装夹和槽位误差")
    axial_mm: Allowance = Field(description="单侧纵向偏差上界，含凸台两端、定位和槽位变化")
    clearance_mm: Length
    reject_mm: Length = Field(description="宽件最小宽度与磨损后最大分档槽宽之间要求保留的差")
    width_step_mm: Length = Field(ge=0.000001)
    pitch_step_mm: Length = Field(ge=0.001)
    pitch_error_mm: Allowance
    min_contact_mm: Length = Field(description="沿插入方向要求的最小有效直壁接触高度")
    lost_height_mm: Allowance = Field(description="插入高度损失，含倒角、根部退让、厚度与高度偏差")
    length_mm: Length
    width_mm: Length
    thickness_mm: Length
    spacing_mm: Length
    marker_mm: Length
    web_mm: Length
    bearing_mm: Length = Field(description="凸台两侧各需的最小名义支承宽度")
    readback: RouteExport | None = None

    @model_validator(mode="after")
    def identities(self):
        if len({s.part_no.casefold() for s in (*self.samples, self)}) != 3:
            raise ValueError("use separate part numbers for both samples and the gauge")
        return self


def _box(x, y, z, a, b, c):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), a, b, c).Solid()


def _measure(solid):
    """Require a centred solid rectangular tab on a flat ledge at the minus X end."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS
    from .jaw_fit import _each

    low, high = _bounds(solid)
    end = low[0]
    faces = []
    for item in _each(solid, TopAbs_FACE):
        f = TopoDS.Face(item)
        surf = BRepAdaptor_Surface(f)
        if surf.GetType() != GeomAbs_Plane:
            continue
        sign = -1 if f.Orientation() == TopAbs_REVERSED else 1
        if math.dist(surf.Plane().Axis().Direction().Coord(), (0, 0, sign)) > 1e-10:
            continue
        a, b = _bounds(f)
        if abs(a[0]-end) <= 1e-7:
            faces.append((a, b, _face_area(f)))
    if len(faces) != 2:
        raise ValueError("expected one end tab and one backing ledge")
    (base, far, support), (top, tip, area) = sorted(faces, key=lambda row: row[0][2])
    x, y, z = tip[0]-end, tip[1]-top[1], top[2]-base[2]
    if (min(x, y, z) <= 1e-4 or far[0] <= tip[0] or base[1] >= top[1] or far[1] <= tip[1]
            or abs(top[1]+tip[1]-base[1]-far[1]) > 1e-7 or abs(area-x*y) > 1e-6
            or abs(support+area-(far[0]-end)*(far[1]-base[1])) > 1e-6):
        raise ValueError("not a complete centred tab and ledge")
    if abs(_common(solid, _box(end, top[1], base[2], x, y, z))-x*y*z) > 1e-6:
        raise ValueError("end tab has voids or relief")
    return dict(width_mm=round(y, 8), length_mm=round(x, 8), height_mm=round(z, 8),
                center_mm=[end+x/2, (top[1]+tip[1])/2, base[2]], support_width_mm=far[1]-base[1],
                forward_mm=far[0]-end-x/2, top_z_mm=high[2])


def _window(q, pair):
    (small, a), (large, b) = pair
    step, tol, wear = map(_q, (q.width_step_mm, q.slot_error_mm, q.wear_mm))
    extra = 2*(_q(q.lateral_mm)+_q(q.clearance_mm))+tol
    left = _q(a["width_mm"])+extra
    right = _q(b["width_mm"])-_q(q.reject_mm)-wear-tol
    low = left+_q(small.width_error_mm)
    high = right-_q(large.width_error_mm)
    first, last = math.ceil(low/step), math.floor(high/step)
    # Bound each independent change on the same manufacturing grid. These
    # are alternatives, never simultaneous allowances or approved tolerances.
    best = round((left+right)/(2*step))*step
    allowance = min(best-left, right-best)
    lateral = _q(q.lateral_mm)+(last*step-low)/2
    result = dict(min_mm=float(low), max_mm=float(high), available_mm=float(high-low),
                  max_equal_width_error_mm=float(allowance) if allowance > 0 else None,
                  max_lateral_mm=float(lateral) if lateral >= 0 else None,
                  extra_separation_mm=float(max(0, first*step-high)))
    if first > last:
        return dict(result, issue="width_overlap" if low > high else "no_grid_point")
    center = (low+high)/2
    chosen = min(max(round(center/step), first), last)*step
    # Both slots retain at least the sorting slot's lower-side margin.
    control = math.ceil((_q(b["width_mm"])+_q(large.width_error_mm)+extra+chosen-low)/step)*step
    length = max(_q(tab["length_mm"]) for _, tab in pair)
    grid = _q(q.pitch_step_mm)
    pitch = math.ceil((length+2*(_q(q.axial_mm)+_q(q.clearance_mm))+_q(q.pitch_error_mm))/grid)*grid
    return dict(result, sort_mm=float(chosen), control_mm=float(control), pitch_mm=float(pitch),
                pass_reserve_mm=float(chosen-low), reject_reserve_mm=float(high-chosen))


def _layout(q, pair, w):
    issues = []
    pitch = _q(w["pitch_mm"])+_q(q.pitch_error_mm)
    radius = (_q(w["control_mm"])+_q(q.slot_error_mm)+_q(q.wear_mm))/2
    x = _q(q.spacing_mm)/2
    edge = _q(q.length_mm)/2-x
    mark = x/3
    marker = _q(q.marker_mm)/2
    if min(edge-radius-pitch/2, _q(q.width_mm)/2-max(radius, marker),
           x-mark-radius-pitch/2-marker, 2*x-pitch-2*radius) < _q(q.web_mm):
        issues.append("gauge_web")
    for _, tab in pair:
        if min(_q(q.thickness_mm), _q(tab["height_mm"]))-_q(q.lost_height_mm) < _q(q.min_contact_mm):
            issues.append("contact_height")
        if _q(tab["forward_mm"]) < edge+_q(q.axial_mm)+_q(q.clearance_mm):
            issues.append("backing_step")
        if min(_q(tab["support_width_mm"]), _q(q.width_mm))/2-radius-_q(q.lateral_mm) < _q(q.bearing_mm):
            issues.append("seat_width")
        if min(_q(w["pitch_mm"])-_q(q.pitch_error_mm), _q(tab["length_mm"])) <= 0:
            issues.append("no_straight_section")
    return list(dict.fromkeys(issues))


def _shape(q, w):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .learn.step_access import _cylinder

    a, b, t, pitch = q.length_mm, q.width_mm, q.thickness_mm, w["pitch_mm"]
    plate = _box(-a/2, -b/2, 0, a, b, t)

    def drill(x, d):
        return _cylinder((x, 0, 0), (0, 0, 1), d/2, -1, t+1)

    for center, diameter in [(-q.spacing_mm/2, w["sort_mm"]), (q.spacing_mm/2, w["control_mm"])]:
        plate = BRepAlgoAPI_Cut(plate, _box(center-pitch/2, -diameter/2, -1, pitch, diameter, t+2)).Shape()
        for x in (center-pitch/2, center+pitch/2):
            plate = BRepAlgoAPI_Cut(plate, drill(x, diameter)).Shape()
    return BRepAlgoAPI_Cut(plate, drill(-q.spacing_mm/6, q.marker_mm)).Shape()


def _trial(q, w):
    features = [dict(feature="hole", name=k, type="slot", face="top", size=k+"W", depth="through",
                     slot_length="Pitch", positions=[[x, 0]]) for k, x in (("Sort", "-Span/2"), ("Control", "Span/2"))]
    features.append(dict(feature="hole", name="Index", type="simple", face="top", size="MarkD",
                         depth="through", positions=[["-Span/6", 0]]))
    part = PartSpec(name="TabGauge", part_no=q.part_no, title="凸台分档试验板", material=q.material,
                    surface_treatment=q.treatment, features=features,
                    parameters=dict(L=q.length_mm, W=q.width_mm, T=q.thickness_mm, Span=q.spacing_mm,
                                    SortW=w["sort_mm"], ControlW=w["control_mm"], MarkD=q.marker_mm,
                                    Pitch=w["pitch_mm"]),
                    base=dict(type="extrude", profile=dict(shape="rect", width="L", height="W"), thickness="T"))
    sheet = DrawingSpec(model=part.name, sheet="A3", projection="first_angle", sections="none",
                        scale=2 if q.length_mm <= 55 and q.width_mm <= 25 and q.thickness_mm <= 10 else "auto",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        title_block=dict(designer="AI", revision=q.revision, Quantity="1"),
                        notes=["仅供台架试验，禁止投产或验收放行。", "近标记孔为分档槽，远侧为对照槽。",
                               f"两槽宽度偏差均为正负{q.slot_error_mm:g}。",
                               f"两槽端圆心距偏差均为正负{q.pitch_error_mm:g}。",
                               "有效直壁不得有毛刺及碰伤。", "先核对照槽，再试分档槽，禁止强压。"])
    return dict(part=part.model_dump(mode="json"), drawing=sheet.for_ai().planning_payload()), summarize(
        check_part(resolve_part(part)))


def _checks(q, pair, solids, plate, w):
    rows = []
    for sample, tab in pair:
        x, y, z = tab["center_mm"]
        solid = solids[sample.part_no]
        for name, sign in (("sort", -1), ("control", 1)):
            # The handle always points away from the body of the sample.
            transform = [[sign, 0, 0, x-q.spacing_mm/2], [0, sign, 0, y], [0, 0, 1, z]]
            placed = _mounted(plate, transform)
            volume = _common(solid, placed)
            expected = (max(0., tab["width_mm"]-w[name+"_mm"])*tab["length_mm"]*
                        min(q.thickness_mm, tab["height_mm"]))
            rows.append(dict(sample=sample.part_no, slot=name, transform_mm=transform,
                             expected_mm3=expected, overlap_mm3=volume,
                             matched=abs(volume-expected) <= 1e-6 and (expected == 0 or volume > 1e-6)))
    return rows


def plan_tab_gauge(q, load):
    solids = {s.part_no: _read(load(s.source)) for s in q.samples}
    pair = sorted([(s, _measure(solids[s.part_no])) for s in q.samples], key=lambda p: p[1]["width_mm"])
    window = _window(q, pair)
    issues = [window["issue"]] if "issue" in window else _layout(q, pair, window)
    rows = []
    comparison = spec = rules = None
    if not issues:
        plate = _shape(q, window)
        if q.readback:
            actual = _read(load(q.readback))
            comparison = _compare_solid(actual, plate)
            comparison["source"] = q.readback.model_dump(mode="json")
            if not comparison["matched"]:
                issues.append("gauge_geometry")
            plate = actual
    if not issues:
        rows = _checks(q, pair, solids, plate, window)
        if not all(r["matched"] for r in rows):
            issues.append("unexpected_contact")
    if not issues:
        spec, rules = _trial(q, window)
        if not rules["passed"]:
            issues.append("part_rules")
            spec = None
    return dict(ok=True, status="hold" if issues else "bench_trial", issues=issues,
                samples=[dict(**sample.model_dump(mode="json"), measured=tab) for sample, tab in pair],
                window=window, checks=rows, readback=comparison, trial=spec, rules=rules,
                scope="guided_normal_insertion_nominal_seat_only", identity_verified=False,
                production_release=False, purchase_authorized=False, motion_authorized=False)
