"""Two carriages sharing a moving plate, with a fixed support and work datum."""
import math
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Pose
from .learn.tripod import Distance
from .rules import check_part, hole_edge_screen_mm
from .slot_layout import Allowance
from .standards import METRIC
from .stepped_joint import _rigid_matrix
from .twin_load import TwinLoads

Thread = Literal["M3", "M4", "M5", "M6", "M8", "M10", "M12"]
EPS = 1e-5


class SpacerFit(Strict):
    """Size a replacement shim around the fixed clearance holes, then budget each groove flank."""
    basis: Label
    plate_no: Label = Field(description="派生基板试件图号，原件不改")
    strategy: Literal["recut", "new_plate"] = Field(
        "recut", description="旧件试扩槽或新制件先开槽再加工原孔组")
    edge_loss_mm: Allowance = Field(description="单边孔位、孔径及垫片外形造成的孔边余壁损失")
    side_loss_mm: Allowance = Field(description="单侧槽壁、垫片轮廓及相对安装偏差合计")
    min_side_gap_mm: Distance
    max_flank_cut_mm: Allowance = Field(description="每侧允许的最大名义扩槽量，零表示不允许改基板")
    min_bore_gap_mm: Distance = Field(description="改动侧成品槽壁至完整圆柱孔的最小名义净距。返修另查切除区。")
    export_step: bool = Field(False, strict=True)


class TwinRefit(Strict):
    basis: Label = Field(description="候选配套、安装高度、孔型、试算中心距、材料和余壁依据")
    rail: RouteExport
    block: RouteExport
    installed_height_mm: Distance
    listed_length_mm: Distance | None = None
    step: Label = Field(description="固定支承座单实体 STEP")
    sha256: Digest
    backing_from_support_mm: Pose
    pitches_mm: list[Distance] = Field(min_length=1, max_length=32, description="两滑块中心距试算值")
    length_mm: Distance
    spacer_width_mm: Distance
    spacer_thickness_mm: Distance
    adapter_width_mm: Distance
    web_mm: Distance
    plate_thread: Thread
    block_thread: Thread
    rail_thread: Thread
    support_depth_mm: Distance
    material: Label
    adapter_no: Label
    spacer_no: Label
    scale: Distance
    spacer_fit: SpacerFit | None = None
    loads: TwinLoads | None = Field(None, description="可选的原方案与候选双滑块偏载比较，含加减速和轴向驱动力")

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.backing_from_support_mm)
        if self.adapter_no.casefold() == self.spacer_no.casefold():
            raise ValueError("use two distinct part numbers")
        if self.spacer_fit and self.spacer_fit.plate_no.casefold() in (
                self.adapter_no.casefold(), self.spacer_no.casefold()):
            raise ValueError("use a distinct trial plate number")
        if self.rail.native_sha256 == self.block.native_sha256 or self.rail.sha256 == self.block.sha256:
            raise ValueError("use distinct rail and block sources")
        return self


def fit_widths(q, old, walls):
    """Drive X relative to the bolt pattern, independent of the groove centre."""
    fit = q.spacer_fit
    diameter = METRIC[q.plate_thread][1]
    required = max(hole_edge_screen_mm(diameter), q.web_mm)
    width = max(q.spacer_width_mm, old["transverse_mm"]+diameter+2*(required+fit.edge_loss_mm))
    envelope = width/2 + fit.min_side_gap_mm + fit.side_loss_mm
    after = [min(walls[0], -envelope), max(walls[1], envelope)]
    cuts = [abs(a-b) for a, b in zip(after, walls, strict=True)]
    edge = (min(width-old["transverse_mm"], q.length_mm-old["pitch_mm"]-old["axial_mm"])-diameter)/2
    issues = []
    if edge-fit.edge_loss_mm < required-EPS:
        issues.append("spacer_end_wall")
    if max(cuts) > fit.max_flank_cut_mm+EPS:
        issues.append("flank_cut_budget")
    if width > q.adapter_width_mm+EPS:
        issues.append("spacer_wider_than_adapter")
    return dict(basis=fit.basis, plate_no=fit.plate_no, input_width_mm=q.spacer_width_mm,
                width_mm=width, wall_required_mm=required, min_edge_mm=edge,
                worst_edge_mm=edge-fit.edge_loss_mm, groove_before_mm=walls, groove_after_mm=after,
                flank_cuts_mm=cuts, nominal_gaps_mm=[abs(a)-width/2 for a in after],
                worst_gaps_mm=[abs(a)-width/2-fit.side_loss_mm for a in after],
                issues=issues, production_release=False)


def grid(pitch, pattern):
    return [[c*pitch/2+i*pattern["axial_mm"]/2, j*pattern["transverse_mm"]/2]
            for c in (-1, 1) for i in (-1, 1) for j in (-1, 1)]


def _web(length, width, holes):
    edge = min(min(length/2-abs(x), width/2-abs(y))-r for (x, y), r in holes)
    between = min(math.dist(a, b)-r-s for (a, r), (b, s) in combinations(holes, 2))
    return min(edge, between)


def rail_windows(window, offsets, holes, radius):
    """Subtract forbidden rail origins for every proposed hole versus every existing bore."""
    windows = [window] if window[1]-window[0] > EPS else []
    for dx, z, r in holes:
        if abs(dx) >= r+radius:
            continue
        reach = math.sqrt((r+radius)**2-dx**2)
        for offset in offsets:
            center = z-offset
            windows = [(a, b) for lo, hi in windows
                       for a, b in ((lo, min(hi, center-reach)), (max(lo, center+reach), hi))
                       if b-a > EPS]
    return windows


def pitch_options(q, old, block, row, travel, reserve, support, holes):
    """All locations along Z relative to the original pair midpoint at rest."""
    original = grid(old["pitch_mm"], old)
    taps = [(v, float(q.plate_thread[1:])/2) for v in original]
    spacer = [(v, METRIC[q.plate_thread][1]/2) for v in original]
    upper = _web(q.length_mm, q.spacer_width_mm, spacer)
    length = row["length_mm"]
    maximum = length-block["length_mm"]-(travel[1]-travel[0])-2*reserve
    results = []
    for pitch in sorted(set([old["pitch_mm"], *q.pitches_mm]), reverse=True):
        issues = []
        mounts = [(v, METRIC[q.block_thread][2]/2) for v in grid(pitch, block)]
        lower = _web(q.length_mm, q.adapter_width_mm, taps+mounts)
        half = (pitch+block["length_mm"])/2
        lo = max(support[0], half+travel[1]+reserve-length)
        hi = min(support[1]-length, -half+travel[0]-reserve)
        if pitch-block["length_mm"] < q.web_mm-EPS:
            issues.append("blocks_too_close")
        if pitch > maximum+EPS:
            issues.append("rail_too_short")
        if upper < q.web_mm-EPS or lower < q.web_mm-EPS:
            issues.append("hole_or_edge_web")
        windows = rail_windows([lo, hi], row["offsets_mm"], holes, float(q.rail_thread[1:])/2+q.web_mm)
        if not windows:
            issues.append("no_rail_origin_window")
        origin = None
        if windows:
            a, b = max(windows, key=lambda w: w[1]-w[0])
            origin = (a+b)/2
        results.append(dict(pitch_mm=pitch, required_length_mm=length-maximum+pitch,
                            spacer_web_mm=upper, adapter_web_mm=lower, origin_windows_mm=windows,
                            trial_origin_mm=origin, issues=issues))
    return dict(max_pitch_by_length_mm=maximum, rows=results)


def adapter_specs(q, old, block, pitch, thickness):
    holes = grid(old["pitch_mm"], old)
    common = dict(Length=q.length_mm)
    plates = {}
    for key, title, number, width, depth, features in (
        ("Adapter", "双滑块转接板试件", q.adapter_no, q.adapter_width_mm, thickness, [
            dict(feature="hole", name="Taps", face="top", type="tapped", size=q.plate_thread, positions=holes),
            dict(feature="hole", name="Seats", face="top", type="counterbore", size=q.block_thread,
                 positions=grid(pitch, block))]),
        ("Spacer", "基板垫片试件", q.spacer_no, q.spacer_width_mm, q.spacer_thickness_mm, [
            dict(feature="hole", name="Pass", face="top", type="simple",
                 size=METRIC[q.plate_thread][1], positions=holes)])):
        part = PartSpec(name=key, part_no=number, title=title, material=q.material,
                        parameters=dict(common, Width=width, Thickness=depth),
                        base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                                  thickness="Thickness"), features=features)
        resolved = resolve_part(part)
        findings = check_part(resolved)
        drawing = DrawingSpec(model=key, sheet="A2", orientation="landscape", scale=q.scale,
                              projection="first_angle", views=[dict(type=t) for t in ("front", "top", "left")],
                              hole_table=True, part_left_reserve_mm=25, title_block=dict(designer="AI", revision="T1"),
                              notes=["双滑块接口试件，禁止采购、加工或运行。", "须复核螺纹、紧固、承载和安装顺序。"])
        plates[key] = dict(part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"),
                           mass_kg=resolved.mass_kg, rules=findings)
    return plates
