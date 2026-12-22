"""Independent upstream and downstream carriers at a straight feeder interface."""
import base64
from hashlib import sha256
from itertools import combinations

from pydantic import Field

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .feed_seat import _common_plate, _part
from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Coordinate, Length
from .learn.slot_bridge import _box
from .learn.step_pair import _bounds, _common, _mounted
from .learn.translation import _box_gap, _gap, check_translation
from .rules import check_part, summarize


class BendSpacing(Strict):
    center_mm: tuple[Coordinate, Coordinate, Coordinate] = Field(description="直段首件登记姿态下的切向参考中心，向 +Z 前进")
    radius_mm: Length = Field(description="弯道圆心在切点的 −Y 方向")
    pitches_mm: list[Length] = Field(min_length=1, max_length=6)
    clearance_mm: Length = Field(description="两件间要求的距离，含相对误差和运行间隙")


class FeedSplit(Strict):
    basis: Label
    outlet_no: Label
    outlet_key: Label = Field(description="neighbors 中被替换的旧出口")
    brace_key: Label
    second_brace_key: Label | None = None
    bend: BendSpacing | None = None
    drive_key: Label
    lip_keys: tuple[Label, Label] = Field(description="原压条，负 Y 在前，正 Y 在后")
    outlet_length_mm: Length
    outlet_width_mm: Length
    outlet_thickness_mm: Length
    outlet_depth_mm: Length
    rail_thickness_mm: Length
    seam_mm: Length
    lip_rise_mm: Length
    lip_inner_mm: Length = Field(description="保留外壁、修内缘后的压条内半宽")
    side_inner_mm: Length = Field(description="出口两侧挡边和压条垫片的内半宽")
    side_height_mm: Length
    guide_error_mm: Length = Field(description="导向与工件所有相对误差合成的距离上界，含位置、形状和振动")

    def check(self, q):
        f = q.feed
        keys = (self.outlet_key, self.brace_key, self.drive_key, *self.lip_keys)
        if self.second_brace_key is not None:
            keys += (self.second_brace_key,)
        if self.bend and (self.bend.clearance_mm < f.indexing.running_gap_mm+f.indexing.axial_error_mm
                          or len(set(self.bend.pitches_mm)) != len(self.bend.pitches_mm)
                          or f.indexing.refill_pitch_mm not in self.bend.pitches_mm):
            raise ValueError("include the straight pitch, independent trials and total pair error budget")
        if (len(set(keys)) != len(keys) or not set(keys) <= q.neighbors.keys()
                or self.outlet_no.casefold() in (q.rail_no.casefold(), f.part_no.casefold())):
            raise ValueError("register distinct outlet, drive, brace and both lips")
        if (self.seam_mm <= 2*f.registration_error_yz_mm[1]+1e-6
                or self.outlet_length_mm <= 2*f.registration_error_yz_mm[1]
                or self.lip_inner_mm >= self.side_inner_mm
                or self.outlet_depth_mm <= f.depth_error_mm
                or self.guide_error_mm < f.registration_error_yz_mm[0]
                or min(self.outlet_thickness_mm-self.outlet_depth_mm-f.depth_error_mm,
                       self.rail_thickness_mm-f.depth_mm-f.depth_error_mm-f.recess_depth_mm,
                       self.outlet_width_mm/2-self.side_inner_mm,
                       f.width_mm/2-self.side_inner_mm) < f.min_web_mm-1e-8):
            raise ValueError("insufficient joint, outlet floor, side land or guide error allowance")


def _outlet(q, width):
    from .learn.bench_export import _roundtrip
    from .learn.channel_export import channel_solid
    from .learn.step_change import _difference

    s, f = q.split, q.feed
    x, y, z = f.support_center_mm
    end = z-f.length_mm/2-q.seam_mm-q.rail_length_mm-s.seam_mm
    z = end-s.outlet_length_mm/2
    a = f.model_copy(update=dict(length_mm=s.outlet_length_mm, width_mm=s.outlet_width_mm,
                                 depth_mm=s.outlet_depth_mm, thickness_mm=s.outlet_thickness_mm,
                                 part_no=s.outlet_no, support_center_mm=(x, y, z)))
    spec = _part(a, width).model_dump()
    spec.update(name="FeedOutlet", title="分段供料出口底板")
    spec["features"] = spec["features"][:1]
    spec["parameters"] = {k: v for k, v in spec["parameters"].items()
                          if k in ("Length", "Width", "Thick", "Channel", "Depth")}
    part = PartSpec.model_validate(spec)
    sheet = DrawingSpec(model=part.name, sheet="A3", part_left_reserve_mm=25, scale="auto",
        views=[dict(type=k) for k in ("front", "top", "left", "iso")],
        sections=[dict(view="front", through=["Relief"])],
        title_block=dict(Project=f.project, revision=f.revision, designer="AI", Quantity="1"),
        notes=["试装件，禁止加工和运行。", f"通槽深 {a.depth_mm} ±{a.depth_error_mm} mm，双肩共面。",
               "两侧挡边单列，另核连接、挠度和振动。"]).for_ai()
    resolved = resolve_part(part)
    plan = plan_part_drawing(sheet, resolved, frame_left_mm=25)
    shape = channel_solid(resolved)
    saved, data = _roundtrip({"Outlet": shape})
    if not _difference(shape, saved["Outlet"])["same_solid"]:
        raise ValueError("outlet changed on STEP readback")
    pose = [[0., 0., 1., x-a.thickness_mm], [0., -1., 0., y], [1., 0., 0., z]]
    from .render_svg import render
    proof = dict(spec=dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()),
                 rules=summarize(check_part(resolved)+check_drawing(plan, render(plan, resolved)[1])), pose_mm=pose,
                 step=dict(sha256=sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                           readback=True, bounds_mm=_bounds(saved["Outlet"])))
    return proof, _mounted(saved["Outlet"], pose), _common_plate(a, width, floor=True)


def _clip(body, x0, x1, y0, y1):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from .learn.channel_export import _solid

    low, high = _bounds(body)
    op = BRepAlgoAPI_Common(body, _box(x0, x1, y0, y1, low[2]-1, high[2]+1))
    if not op.IsDone():
        raise ValueError("failed to isolate a continuous lip or spacer")
    return _solid(op.Shape())


def guide_gap(work, guide, stroke):
    """A single enlarged box contains all guide positions relative to the translating product."""
    (x, y, z), (a, b, c) = _bounds(guide)
    return max(0., _gap(work, _box(x, a, y, b, z, c+stroke))-1e-6)


def _overlaps(objects):
    zero = (0.,)*3
    boxes = {k: _bounds(v) for k, v in objects.items()}
    return {a+"/"+b: vol for (a, s), (b, t) in combinations(objects.items(), 2)
            if _box_gap(boxes[a], boxes[b], zero, zero) <= 1e-6 and (vol := _common(s, t))}


def _paired_bearing(first, second):
    from .learn.feed_bearing import _GUARD, _hull, _margin, _point

    rows = (first, second)
    if (any(not row["hull_yz_mm"] or row["overlap_mm3"] for row in rows)
            or first["center_yz_mm"] != second["center_yz_mm"] or first["error_yz_mm"] != second["error_yz_mm"]):
        return dict(supported=False, reason="missing_coplanar_bearing")
    levels = [p["x_mm"] for row in rows for p in row["patches"]]
    if max(levels)-min(levels) > 1e-9:
        return dict(supported=False, reason="unequal_levels")
    hull = _hull({tuple(p): _point(p) for row in rows for p in row["hull_yz_mm"]})
    margin, edge, corner = _margin(hull, first["center_yz_mm"], first["error_yz_mm"])
    return dict(supported=margin > _GUARD, margin_mm=margin, limiting_edge_yz_mm=edge,
                limiting_center_yz_mm=corner, hull_yz_mm=hull,
                area_mm2=sum(row["area_mm2"] for row in rows), scope="unloaded_outlet_only")


def split_station(q, work, width, supports, fixed, neighbors, stroke, floor_mm):
    from .learn.feed_bearing import inspect_bearing
    from .learn.tripod import _centroid

    s, f = q.split, q.feed
    x, y, _ = f.support_center_mm
    dy, _ = f.registration_error_yz_mm
    if (width+f.width_error_mm)/2+dy >= s.side_inner_mm:
        raise ValueError("side guides would overhang the channel core")
    proof, outlet, core = _outlet(q, width)
    supports["Outlet"] = outlet
    z0, z1 = (point[2] for point in _bounds(outlet))
    guide = dict(Drive=neighbors[s.drive_key], Brace=neighbors[s.brace_key])
    contacts = [("Rail", "Drive"), ("Outlet", "Brace")]
    issues = []
    depth_gap = floor_mm+s.outlet_depth_mm-f.depth_mm
    if depth_gap <= f.clearance_mm+1e-6:
        issues.append("outlet_floor_clearance")
    if not proof["rules"]["passed"]:
        issues.append("outlet_drawing_rules")
    removed = neighbors[s.outlet_key]
    legacy = dict(outlet_sha256=q.neighbors[s.outlet_key].sha256, old_bounds_mm=_bounds(removed),
                  replacement_bounds_mm=_bounds(outlet), lip_gaps_mm={})
    for sign, key, suffix in zip((-1, 1), s.lip_keys, ("L", "R"), strict=True):
        body = neighbors[key]
        lo, hi = _bounds(body)
        inner, outer = sorted([sign*(lo[1]-y), sign*(hi[1]-y)])
        thickness = x-lo[0]
        h = s.lip_rise_mm-thickness
        if (inner <= 0 or inner > s.lip_inner_mm+1e-6 or outer-s.side_inner_mm < f.min_web_mm
                or h <= 0 or h > hi[0]-lo[0]+1e-6):
            raise ValueError("cannot trim the registered lip or derive the spacer from its slots")
        legacy["lip_gaps_mm"][suffix] = guide_gap(work, body, stroke)

        def limits(start, stop):
            return sorted((y+sign*start, y+sign*stop))

        lip = _clip(body, lo[0]-1, hi[0]+1, *limits(s.lip_inner_mm, outer+1))
        shim = _clip(body, lo[0], lo[0]+h, *limits(s.side_inner_mm, outer+1))
        guide["Lip"+suffix] = _mounted(lip, translate(s.lip_rise_mm, 0., 0.)[:3])
        guide["Shim"+suffix] = _mounted(shim, translate(thickness, 0., 0.)[:3])
        guide["Cheek"+suffix] = _box(x, x+s.side_height_mm, *limits(s.side_inner_mm, s.outlet_width_mm/2), z0, z1)
        contacts.extend([("Lip"+suffix, "Shim"+suffix), ("Shim"+suffix, "Rail"), ("Cheek"+suffix, "Outlet")])
    used = {s.outlet_key, s.drive_key, s.brace_key, *s.lip_keys}
    if s.second_brace_key:
        used.add(s.second_brace_key)
        guide["SecondBrace"] = neighbors[s.second_brace_key]
        contacts.append(("Outlet", "SecondBrace"))
    guide.update({f"Extra_{k}": v for k, v in neighbors.items() if k not in used})
    bodies = dict(**supports, **fixed, **guide)
    hits = _overlaps(bodies)
    if hits:
        issues.append("split_static_overlap")
    bearings = {}
    for a, b in contacts:
        row = inspect_bearing(bodies[a], bodies[b], _centroid(bodies[a]), f.center_error_yz_mm)
        bearings[a+"/"+b] = row
        if not row["supported"] and not (a == "Outlet" and s.second_brace_key):
            issues.append("bearing:"+a)
    if s.second_brace_key:
        joint = _paired_bearing(bearings["Outlet/Brace"], bearings["Outlet/SecondBrace"])
        if _common(guide["Brace"], guide["SecondBrace"]):
            joint = dict(supported=False, reason="overlapping_braces")
        bearings["Outlet/Pair"] = joint
        if not joint["supported"]:
            issues.append("bearing:Outlet")
    gaps = {k: guide_gap(work, v, stroke) for k, v in guide.items()}
    for k, gap in gaps.items():
        if gap <= f.indexing.running_gap_mm+s.guide_error_mm:
            check = check_translation({"Product": work}, {k: guide[k]}, [(0., 0., -stroke), (0., 0., 0.)],
                                      f.indexing.running_gap_mm+s.guide_error_mm, 96)
            if check["status"] == "clear":
                gaps[k] = check["limiting_bound"]["gap_lower_mm"]
            else:
                issues.append("guide_clearance_unproven:"+k)
    report = dict(issues=issues, legacy=legacy, outlet=proof, floor_gap_mm=depth_gap,
                  outlet_seam_lower_mm=s.seam_mm-2*f.registration_error_yz_mm[1],
                  full_travel_gap_lower_mm=gaps, error_mm=s.guide_error_mm, bearings=bearings,
                  static_overlap_mm3=hits, status="hold", production_release=False, motion_authorized=False,
                  pending=["inlet_curve", "fasteners_and_lip_mounts", "retention_and_lateral_motion",
                           "vibration_and_joint_motion", "assembly_stability_and_strength", "optical_path"])
    if s.bend:
        from .learn.bend_spacing import inspect_bend_spacing
        report["bend_spacing"] = inspect_bend_spacing(work, **s.bend.model_dump())
        if any(t["pitch_mm"] == f.indexing.refill_pitch_mm and t["status"] != "clear"
               for t in report["bend_spacing"]["trials"]):
            issues.append("straight_pitch_on_bend")
    return report, core, guide
