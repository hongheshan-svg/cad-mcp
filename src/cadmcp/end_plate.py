"""Common non-contact end plate for straight axial approach to alternative products."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.product_bands import slice_x
from .learn.step_pair import _bounds, _common, _mounted, _volume
from .learn.step_sections import _compare_solid
from .learn.tripod import Coordinate, Distance
from .rules import check_part, summarize

ErrorBound = Annotated[float, Field(strict=True, ge=0, le=1000, allow_inf_nan=False)]


class EndSite(Strict):
    side: Literal["-X", "+X"]
    inner_x_mm: Coordinate
    center_yz_mm: tuple[Coordinate, Coordinate]


class EndPlate(Strict):
    basis: Label
    part_no: Label
    material: Label
    sites: list[EndSite] = Field(min_length=1, max_length=2)
    width_mm: Distance
    height_mm: Distance
    thickness_mm: Distance
    pitch_mm: Distance
    mounting_diameter_mm: Distance
    min_web_mm: Distance
    axial_loss_mm: ErrorBound = Field(description="向内越程、姿态和轮廓误差的轴向总上界")
    radial_loss_mm: ErrorBound = Field(description="偏心、倾斜、轮廓及孔位误差的全程径向总上界")
    bore_deviation_mm: Distance
    gap_mm: Distance
    bores_mm: list[Distance] = Field(min_length=1, max_length=12, description="按综合成本和制造安装优先次序")

    @model_validator(mode="after")
    def check(self):
        if len(set(self.bores_mm)) != len(self.bores_mm) or len({s.side for s in self.sites}) != len(self.sites):
            raise ValueError("duplicate end or bore")
        if len(self.sites) == 2:
            x = {s.side: s.inner_x_mm for s in self.sites}
            if x["+X"]-x["-X"] <= 2*self.axial_loss_mm:
                raise ValueError("crossed end plate limits")
        return self


def _drawing(t, bore, request):
    part = PartSpec(name="EndPlate", title="端部避让试板", part_no=t.part_no, material=t.material,
                    surface_treatment="试算待核",
                    parameters=dict(Width=t.width_mm, Height=t.height_mm, Thick=t.thickness_mm,
                                    Pitch=t.pitch_mm, MountD=t.mounting_diameter_mm, Bore=bore),
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="rect", width="Width", height="Height")),
                    features=[dict(feature="hole", name="Passage", face="top", type="simple", size="Bore",
                                   depth="through", positions=[[0, 0]],
                                   diameter_tolerance=dict(lower=-t.bore_deviation_mm, upper=t.bore_deviation_mm)),
                              dict(feature="hole", name="Mount", face="top", type="simple", size="MountD",
                                   depth="through", pattern=dict(kind="grid", origin=["-Pitch/2", 0],
                                                                 nx=2, ny=1, dx="Pitch", dy=0))])
    scale = 2 if t.width_mm <= 65 and t.height_mm <= 45 and t.thickness_mm <= 20 else "auto"
    sheet = DrawingSpec(model=part.name, sheet="A3", scale=scale, part_left_reserve_mm=25,
                        title_block=dict(Project=request.project, revision=request.revision,
                                         designer="AI", Quantity=str(len(t.sites))),
                        notes=["仅限数字试装，禁止加工、投产。", "沿产品端部轴向直进，中心孔避让。",
                               "安装基准与孔位公差待核。", "未验证承载、密封及周边机构。"]).for_ai()
    resolved = resolve_part(part)
    plan = plan_part_drawing(sheet, resolved, frame_left_mm=25)
    rules = summarize(check_part(resolved)+check_drawing(plan))
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), rules


def _window(site, body, loss):
    sign = 1 if site.side == "+X" else -1
    y, z = site.center_yz_mm
    x = site.inner_x_mm
    matrix = [[0, 0, sign, x], [sign, 0, 0, y], [0, 1, 0, z]]
    lo, hi = _bounds(body)
    if not lo[0] < x < hi[0]:
        raise ValueError("plate must straddle a product end, check datum and side")
    # Union of all possible inner-face positions, including approach from outside.
    a, b = (x-loss, hi[0]+1) if sign > 0 else (lo[0]-1, x+loss)
    piece = slice_x(body, a, b)
    return piece, dict(side=site.side, transform_mm=matrix, swept_x_mm=[a, b],
                       end_volume_mm3=_volume(piece))


def _fits(piece, window, radius):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .learn.step_access import _cylinder

    a, b = window["swept_x_mm"]
    _, y, z = [r[3] for r in window["transform_mm"]]
    tool = _cylinder([0, y, z], [1, 0, 0], radius, a-1, b+1)
    cut = BRepAlgoAPI_Cut(piece, tool)
    if not cut.IsDone() or cut.Shape().IsNull():
        raise ValueError("end containment unresolved")
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    if TopExp_Explorer(cut.Shape(), TopAbs_SOLID).More():
        return False
    return abs(_common(piece, tool)-window["end_volume_mm3"]) <= 1e-7


def _expected(t, bore):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder

    solid = BRepPrimAPI_MakeBox(gp_Pnt(-t.width_mm/2, -t.height_mm/2, 0),
                               t.width_mm, t.height_mm, t.thickness_mm).Shape()
    for x in (0, -t.pitch_mm/2, t.pitch_mm/2):
        diameter = t.mounting_diameter_mm if x else bore
        tool = _cylinder([x, 0, 0], [0, 0, 1], diameter/2, -1, t.thickness_mm+1)
        solid = BRepAlgoAPI_Cut(solid, tool).Shape()
    return solid


def plan_end_plate(report, request, bodies, exports):
    from .learn.step_scene import _StepSources

    t = request.end_plate
    windows, trials = [], []
    result = report["end_clearance"] = dict(windows=[], trials=trials, selected_mm=None,
                                          motion_authorized=False, purchase_authorized=False)
    for body, variant in zip(bodies, request.variants, strict=True):
        for site in t.sites:
            piece, row = _window(site, body, t.axial_loss_mm)
            row.update(variant=variant.name)
            result["windows"].append(row)
            windows.append((piece, row, body))
    for bore in t.bores_mm:
        # Nominal web around the mounting holes, maximum diameter at the passage.
        d = bore+t.bore_deviation_mm
        m = t.mounting_diameter_mm
        web = min(t.width_mm-t.pitch_mm-m, t.height_mm-max(m, d), t.pitch_mm-m-d)/2
        radius = (bore-t.bore_deviation_mm)/2-t.radial_loss_mm-t.gap_mm
        row = dict(bore_mm=bore, effective_radius_mm=radius, web_mm=web, fits=[])
        trials.append(row)
        if radius <= 0 or web < t.min_web_mm:
            row["issue"] = "invalid_radius_or_web"
            continue
        row["fits"] = [_fits(piece, window, radius) for piece, window, _ in windows]
        if not all(row["fits"]):
            row["issue"] = "swept_clearance"
            continue
        job, rules = _drawing(t, bore, request)
        row["rules"] = rules
        if not rules["passed"] or rules["warnings"]:
            row["issue"] = "drawing_or_part_rules"
            continue
        result["selected_mm"] = bore
        if request.built_end_plate:
            solid = _StepSources()[exports["built_end_plate"], request.built_end_plate.sha256]
            check = result["export_check"] = _compare_solid(_expected(t, bore), solid)
            check["overlap_mm3"] = [_common(_mounted(solid, w["transform_mm"]), body)
                                    for _, w, body in windows]
            if not check["matched"] or any(check["overlap_mm3"]):
                report["pending"].append("复核端板导出实体、位姿和端部干涉")
                return report
        report.update(status="hold", jobs=[job])
        report["pending"].append("只核产品沿 X 直进避让，安装孔、支承、相邻件、工艺姿态和实际误差仍待复核")
        return report
    report["pending"].append("无共用孔径通过，核对端部差异、安装位置与加工余壁")
    return report
