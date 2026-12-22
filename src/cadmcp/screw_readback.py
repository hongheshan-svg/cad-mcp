"""Compare smooth screw solids to unthreaded pilot solids. Never waive clashes."""
import math
from collections import Counter
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .ir.assembly import MountingSite
from .ir.common import Strict
from .joint_loads import Vector
from .joint_preload import Nonnegative, Positive, Source
from .screw_supply import ScrewSupply, compare_supply


class ThreadEvidence(Strict):
    source: Source = Field(description="图号、版本、表行或供应商数据来源。禁止用文件名推断")
    major_mm: Positive
    pitch_mm: Positive
    hand: Literal["RH", "LH", "unknown"]
    tolerance: Source | None = None


class TapGroup(Strict):
    tap: Source
    drawing_face: Literal["正面", "背面"] | None = Field(None, description="按图纸基准确认的安装面，用于双面平板试装图注")
    thread: ThreadEvidence
    quantity: int = Field(strict=True, ge=1, le=512)
    entries_mm: list[Vector] = Field(min_length=1, max_length=512, description="由孔表或图纸尺寸独立还原的装配坐标")
    inward: Vector
    pilot_mm: Positive
    pilot_depth_mm: Positive
    thread_depth_mm: Positive
    through: bool = Field(strict=True, description="全厚攻丝通孔。盲底孔填 false")

    @model_validator(mode="after")
    def validate_group(self):
        if (len(self.entries_mm) != self.quantity or abs(math.hypot(*self.inward)-1) > 1e-8
                or self.pilot_mm >= self.thread.major_mm or self.thread_depth_mm > self.pilot_depth_mm
                or (self.through and self.thread_depth_mm != self.pilot_depth_mm)):
            raise ValueError("inconsistent tap drawing group")
        return self


class BlindBottom(Strict):
    basis: Source = Field(description="盲孔钻尖和连续实体范围的证据")
    point_depth_mm: Nonnegative = Field(description="直孔段末端至钻尖的轴向深度，平底填零")
    solid_depth_mm: Positive = Field(description="自入口至已核实连续母材末端的深度，须覆盖完整孔底")


class ScrewPose(Strict):
    instance: Source
    site: MountingSite
    shoulder_mm: Vector = Field(description="复开读回的头下支承面中心，装配坐标")
    tip_mm: Vector = Field(description="复开读回的杆端中心，装配坐标")
    major_mm: Positive = Field(description="按图纸确认的配作螺纹公称直径")
    thread_depth_mm: Positive
    shank_mm: Positive = Field(description="光杆模型实测直径")
    root_mm: Positive = Field(description="头下圆角在支承面处的外径")
    head_mm: Positive
    head_height_mm: Positive
    mouth_drop_mm: Nonnegative = Field(0, description="原沉孔基面至局部最低孔口的降面量")
    radial_allowance_mm: Nonnegative = Field(0, description="径向误差单边损失，含孔径和位置偏差")
    tip_diameter_mm: Positive
    tip_chamfer_mm: Nonnegative
    blind_bottom: BlindBottom | None = None
    external_thread: ThreadEvidence | None = None
    through_tap: bool | None = Field(None, strict=True, description="实测全厚攻丝通孔或盲底孔，未知时留空")

    @model_validator(mode="after")
    def direct(self):
        s = self.site
        if s.seat_depth_mm is not None and self.mouth_drop_mm >= s.seat_depth_mm:
            raise ValueError("mouth drop reaches screw seat")
        if self.blind_bottom is not None and (
                self.through_tap is not False or self.thread_depth_mm > s.drill_depth_mm
                or self.blind_bottom.solid_depth_mm <= s.drill_depth_mm + self.blind_bottom.point_depth_mm):
            raise ValueError("require a confirmed blind pilot and stock beyond its point")
        if (s.hole_type != "counterbore" or s.drill_profile or s.clearance_groove
                or any(abs(v) > 1e9 for v in (*s.entry_mm, s.clearance_diameter_mm, s.web_mm,
                                                s.drill_depth_mm, s.seat_depth_mm, s.seat_diameter_mm))
                or self.instance in (s.tap, s.plate) or self.thread_depth_mm > s.drill_depth_mm
                or not s.drill_diameter_mm < self.major_mm < s.clearance_diameter_mm
                or not self.tip_diameter_mm <= self.shank_mm <= self.root_mm < self.head_mm
                or (self.tip_chamfer_mm == 0) != (self.tip_diameter_mm == self.shank_mm)
                or math.dist(self.tip_mm, self.shoulder_mm) <= self.tip_chamfer_mm):
            raise ValueError("expected a straight pilot and a directly seated cylindrical screw")
        return self


class ScrewHit(Strict):
    components: tuple[Source, Source]
    volume_mm3: Positive
    centroid_mm: Vector | None = None


class ScrewReadback(Strict):
    basis: Source
    method: Literal["exact"]
    screws: list[ScrewPose] = Field(min_length=1, max_length=512)
    hits: list[ScrewHit] = Field(max_length=4096, description="全部精确干涉，缺少形心时不做重叠归因")
    unconfirmed_count: int = Field(strict=True, ge=0)
    tap_groups: list[TapGroup] = Field(default_factory=list, max_length=512)
    supply: ScrewSupply | None = None

    @model_validator(mode="after")
    def unique(self):
        if sum(g.quantity for g in self.tap_groups) > 512:
            raise ValueError("too many drawing entries")
        names = {x.instance for x in self.screws}
        if self.supply and set(self.supply.heads) != names:
            raise ValueError("expected a head type for every screw occurrence")
        if (len(names) != len(self.screws) or any({x.site.tap, x.site.plate} & names for x in self.screws)
                or len({(x.site.tap, x.site.entry_mm) for x in self.screws}) != len(names)
                or any(h.components[0] == h.components[1] for h in self.hits)):
            raise ValueError("duplicate or ambiguous occurrence or site")
        return self


def pilot_overlap(*, shank_mm, pilot_mm, tip_diameter_mm, tip_chamfer_mm, depth_mm):
    """Volume and axial centroid from the pilot entrance for coaxial ideal solids.

    Requires a continuous cylindrical pilot over the full projection. Independent
    of the head seat, so a slotted joint does not need a fictitious counterbore.
    """
    if not all(type(v) in (int, float) and 0 <= v <= 1e12 and math.isfinite(v)
               for v in (shank_mm, pilot_mm, tip_diameter_mm, tip_chamfer_mm, depth_mm)):
        raise ValueError("expected finite nonnegative pilot dimensions")
    if (not 0 < pilot_mm < shank_mm or not 0 < tip_diameter_mm <= shank_mm
            or tip_chamfer_mm >= depth_mm or (tip_chamfer_mm == 0) != (tip_diameter_mm == shank_mm)):
        raise ValueError("inconsistent shank, pilot, tip or projection")
    radius, pilot, end = shank_mm/2, pilot_mm/2, tip_diameter_mm/2
    h, depth = tip_chamfer_mm, depth_mm
    span = depth-h
    if end < pilot:
        # Only the part of the chamfer outside the bore contributes. Keep
        # its start fixed, or the predicted centroid shifts toward the tip.
        h *= (radius-pilot)/(radius-end)
        end = pilot
    # Subtract pilot before squaring to retain precision for thin annuli.
    outer = (radius-pilot)*(radius+pilot)
    inner = (end-pilot)*(end+pilot)
    cross = (radius-pilot)*end + pilot*(end-pilot)
    body = span*outer
    cone = h*(outer+cross+inner)/3
    moment = h*h*(outer+2*cross+3*inner)/12
    if body + cone <= 0:
        raise ValueError("pilot overlap below numeric resolution")
    mid = (body*span/2 + cone*span + moment)/(body+cone)
    return math.pi*(body+cone), mid


def _bottom_overlap(x: ScrewPose, depth: float) -> dict:
    """Integrate a coaxial shank and its tip against a cylindrical pilot and drill point."""
    wall = x.site.drill_depth_mm
    point = x.blind_bottom.point_depth_mm
    pilot = x.site.drill_diameter_mm / 2
    radius, tip = x.shank_mm / 2, x.tip_diameter_mm / 2
    start = depth - x.tip_chamfer_mm
    stop = wall + point
    stock = x.blind_bottom.solid_depth_mm
    result = dict(cylindrical_overrun_mm=depth-wall, beyond_point_mm=max(0., depth-stop),
                  basis=x.blind_bottom.basis, matches_native=False)
    if depth > stock:
        return dict(result, status="outside_known_stock")

    def shank(z):
        if z <= start:
            return radius
        return tip + (radius-tip) * ((depth-z)/x.tip_chamfer_mm)

    def bore(z):
        if z <= wall:
            return pilot
        return pilot * max(0., stop-z) / point

    # On each span the two radii vary linearly. Clip at their crossing
    # before integrating the quadratic area and its first moment.
    def integrate(a, b, u, v):
        r, s = shank(a), shank(b)
        left, right = r-u, s-v
        if max(left, right) <= 0:
            return 0., 0.
        if min(left, right) < 0:
            t = left/(left-right)
            cross, z = r + t*(s-r), a + t*(b-a)
            if left < 0:
                a, r, u = z, cross, cross
            else:
                b, s, v = z, cross, cross
        first, last = (r-u)*(r+u), (s-v)*(s+v)
        mixed = (r-u)*s + u*(s-v)
        volume = math.pi*(b-a)*(first + mixed + last)/3
        moment = a*volume + math.pi*(b-a)**2*(first + 2*mixed + 3*last)/12
        return volume, moment

    cuts = sorted({0., start, wall, min(stop, depth), depth})
    volume = moment = bottom = 0.
    for a, b in zip(cuts, cuts[1:]):
        # A flat bottom has a step at the wall, not a cone down to the tip.
        u, v = (0., 0.) if a >= stop else (bore(a), bore(b))
        dv, dm = integrate(a, b, u, v)
        volume += dv
        moment += dm
        if a >= wall:
            bottom += dv - integrate(a, b, pilot, pilot)[0]
    if volume <= 0:
        raise ValueError("blind overlap below numeric resolution")
    center = [v + n*moment/volume for v, n in zip(x.site.entry_mm, x.site.inward)]
    return dict(result, status="diagnostic_only", predicted_volume_mm3=volume,
                predicted_centroid_mm=center, extra_over_straight_pilot_mm3=max(0., bottom))


def _drawing_check(req):
    entries = [(i, j, g, point) for i, g in enumerate(req.tap_groups)
               for j, point in enumerate(g.entries_mm)]
    matches = [[k for k, (_, _, g, p) in enumerate(entries)
                if g.tap == x.site.tap and math.dist(p, x.site.entry_mm) <= 1e-5] for x in req.screws]
    used = [k for ids in matches for k in ids]
    rows = []
    for x, ids in zip(req.screws, matches, strict=True):
        row = dict(instance=x.instance, drawing_issues=[], pair_issues=[])
        rows.append(row)
        if not ids or len(ids) != 1 or used.count(ids[0]) != 1:
            row["drawing_issues"].append("missing_entry" if not ids else "ambiguous_entry")
            continue
        i, j, g, _ = entries[ids[0]]
        row.update(group=i, entry=j, source=g.thread.source)
        if x.through_tap is None:
            row["drawing_issues"].append("through_unverified")
        elif x.through_tap != g.through:
            row["drawing_issues"].append("through_mismatch")
        for name, error in (("axis", math.dist(g.inward, x.site.inward)),
                            ("major", abs(g.thread.major_mm-x.major_mm)),
                            ("pilot", abs(g.pilot_mm-x.site.drill_diameter_mm)),
                            ("pilot_depth", abs(g.pilot_depth_mm-x.site.drill_depth_mm)),
                            ("thread_depth", abs(g.thread_depth_mm-x.thread_depth_mm))):
            if error > 1e-5:
                row["drawing_issues"].append(name)
        ext = x.external_thread
        if ext is None:
            row["pair_issues"].append("external_thread_unverified")
            continue
        for field in ("major_mm", "pitch_mm", "hand"):
            if field == "hand" and "unknown" in (ext.hand, g.thread.hand):
                row["pair_issues"].append("hand_unverified")
            elif getattr(ext, field) != getattr(g.thread, field):
                row["pair_issues"].append(field)
    unused = [[i, j] for k, (i, j, _, _) in enumerate(entries) if k not in used]
    return dict(rows=rows, unused_entries=unused, production_release=False,
                status="hold" if unused or any(r["drawing_issues"] or r["pair_issues"] for r in rows)
                else "nominal_only", pending=["tolerance_fit", "full_thread_engagement", "physical_threads"])


def _trial_notes(req, rows, drawing, matched):
    """Only a two-sided plate with uniform stations can use this short note format."""
    if not any(g.drawing_face for g in req.tap_groups):
        return None

    def hold(reason):
        return dict(status="hold", reason=reason, notes=[], production_release=False)

    groups = {g.drawing_face: g for g in req.tap_groups}
    if len(req.tap_groups) != 2 or set(groups) != {"正面", "背面"}:
        return hold("face_labels")
    front, back = groups["正面"], groups["背面"]
    if front.tap != back.tap or math.dist(front.inward, [-x for x in back.inward]) > 1e-7:
        return hold("opposite_faces")
    levels = []
    for g in (front, back):
        depths = [sum(c*n for c, n in zip(p, front.inward)) for p in g.entries_mm]
        if max(depths)-min(depths) > 1e-5:
            return hold("nonplanar_entries")
        levels.append(min(depths))
    thickness = levels[1]-levels[0]
    if thickness <= 1e-5:
        return hold("face_order")
    if any((abs(g.pilot_depth_mm-thickness) > 1e-5 if g.through else g.pilot_depth_mm >= thickness)
           for g in (front, back)):
        return hold("plate_thickness")
    if (drawing["unused_entries"] or any(x["drawing_issues"] for x in drawing["rows"])
            or any(x["issues"] for x in rows) or req.unconfirmed_count or len(matched) != len(req.hits)):
        return hold("incomplete_geometry")
    notes = ["试装验证，禁止投产及采购。"]
    projections = []
    for side in ("正面", "背面"):
        indexes = [i for i, row in enumerate(drawing["rows"]) if req.tap_groups[row["group"]].drawing_face == side]
        plates = Counter(req.screws[i].site.plate for i in indexes)
        lengths = {round(math.dist(req.screws[i].shoulder_mm, req.screws[i].tip_mm), 6) for i in indexes}
        depths = {round(rows[i]["projection_mm"], 6) for i in indexes}
        group = groups[side]
        if len(set(plates.values())) != 1 or len(lengths) != 1 or len(depths) != 1:
            return hold("nonuniform_stations")
        size = f"M{group.thread.major_mm:.12g}×{lengths.pop():.12g}"
        notes.append(f"{side}每站 {next(iter(plates.values()))} 件 {size}，共 {len(indexes)} 件。")
        projections.append(f"{side}伸入 {depths.pop():.12g}")
    notes.extend(["，".join(projections)+"。", f"按光杆建模，底孔重叠 {len(matched)} 处待核。",
                  "螺纹配合、扭矩和防松待核。"])
    return dict(status="diagnostic_only", notes=notes, production_release=False)


def check_screw_readback(req: ScrewReadback) -> dict:
    pairs = {}
    for i, hit in enumerate(req.hits):
        pairs.setdefault(frozenset(hit.components), []).append(i)
    rows, matched = [], set()
    for x in req.screws:
        s = x.site
        offset = [p-e for p, e in zip(x.tip_mm, s.entry_mm)]
        depth = sum(v*n for v, n in zip(offset, s.inward))
        lateral = math.dist(offset, [depth*n for n in s.inward])
        seat = math.dist(x.shoulder_mm, [v-n*s.web_mm for v, n in zip(s.entry_mm, s.inward)])
        # Use decimal limits so a nominal line-to-line fit cannot pass by rounding.
        def gap(outer, inner):
            return float((Decimal(str(outer))-Decimal(str(inner)))/2 - Decimal(str(x.radial_allowance_mm)))

        metrics = dict(head_radial=gap(s.seat_diameter_mm, x.head_mm),
                       head_recess=float(Decimal(str(s.seat_depth_mm))-Decimal(str(x.mouth_drop_mm))
                                         - Decimal(str(x.head_height_mm))),
                       fillet_radial=gap(s.clearance_diameter_mm, x.root_mm),
                       bearing_width=gap(x.head_mm, s.clearance_diameter_mm),
                       thread_reserve=x.thread_depth_mm-depth)
        issues = [k for k, v in metrics.items() if v < 0 or (v == 0 and k not in ("head_recess", "thread_reserve"))]
        if abs(x.major_mm-x.shank_mm) > 1e-6:
            issues.append("diameter_mismatch")
        if seat > 1e-5 or lateral > 1e-5:
            issues.append("pose_mismatch")
        if depth <= 0:
            issues.append("no_entry")
        elif depth <= x.tip_chamfer_mm or x.shank_mm <= s.drill_diameter_mm:
            issues.append("unsupported_tip")
        ids = pairs.get(frozenset((x.instance, s.tap)), [])
        row = dict(instance=x.instance, projection_mm=depth, margins_mm=metrics, issues=issues,
                   seat_error_mm=seat, tip_offset_mm=lateral, tap_hit_indices=ids)
        if x.through_tap is False and depth > s.drill_depth_mm:
            issues.append("blind_pilot_overrun")
            if x.blind_bottom and not {"pose_mismatch", "unsupported_tip", "diameter_mismatch"}.intersection(issues):
                bottom = row["blind_bottom"] = _bottom_overlap(x, depth)
                hit = req.hits[ids[0]] if len(ids) == 1 else None
                if (bottom["status"] == "diagnostic_only" and hit and hit.centroid_mm is not None
                        and math.dist(hit.centroid_mm, bottom["predicted_centroid_mm"]) <= 1e-5
                        and math.isclose(hit.volume_mm3, bottom["predicted_volume_mm3"], rel_tol=1e-6, abs_tol=1e-7)):
                    bottom["matches_native"] = True
        if not issues:
            volume, mid = pilot_overlap(shank_mm=x.shank_mm, pilot_mm=s.drill_diameter_mm,
                                        tip_diameter_mm=x.tip_diameter_mm, tip_chamfer_mm=x.tip_chamfer_mm,
                                        depth_mm=depth)
            center = [v+mid*n for v, n in zip(s.entry_mm, s.inward)]
            row.update(predicted_volume_mm3=volume, predicted_centroid_mm=center)
            hit = req.hits[ids[0]] if len(ids) == 1 else None
            if (hit and hit.centroid_mm is not None and math.dist(hit.centroid_mm, center) <= 1e-5
                    and math.isclose(hit.volume_mm3, volume, rel_tol=1e-6, abs_tol=1e-7)):
                matched.add(ids[0])
            else:
                issues.append("pilot_overlap_unverified")
        rows.append(row)
    drawing = _drawing_check(req) if req.tap_groups else None
    return dict(status="diagnostic_only", production_release=False, basis=req.basis, screws=rows,
                drawing_check=drawing, trial_notes=_trial_notes(req, rows, drawing, matched),
                supply_check=compare_supply(req.supply, req.screws) if req.supply else None,
                confirmed_count=len(req.hits), unconfirmed_count=req.unconfirmed_count,
                pilot_pattern_indices=sorted(matched), other_hit_indices=sorted(set(range(len(req.hits)))-matched),
                pending=["all_native_interferences", "thread_geometry_and_engagement", "tool_access", "loads"])
