"""Trial through-channel seat for a single workpiece leaving a linear feed."""
import base64
from hashlib import sha256

from pydantic import Field, model_validator

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .feed_index import FeedIndex, inspect_index
from .guide_screw_check import RouteExport
from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Coordinate, Length, Pose
from .learn.step_pair import _bounds, _mounted, _read
from .rules import check_part, summarize
from .stepped_joint import _rigid_matrix
from .top_station import FeedProxy


class FeedSeat(Strict):
    basis: Label = Field(description="沿 +Z 供料、+X 抬起，工件均质试算。说明支承面、排队、尺寸和误差依据")
    product: RouteExport
    drive_from_product_mm: Pose
    original: FeedProxy
    rear: FeedProxy = Field(description="紧邻待取工件的后件，独立于原槽板")
    following: FeedProxy = Field(description="第二个排队件，与首个后件同一试算姿态系")
    upstream: list[FeedProxy] = Field(default_factory=list, max_length=12,
        description="第二后件之后从近到远的独立试算件，逐处分组检查退料边界")
    track: FeedProxy = Field(description="紧邻支承板的上游导轨局部实体")
    holdback_trials_mm: list[Length] = Field(min_length=1, max_length=4, description="整列沿 −Z 分隔的独立试算量")
    support_center_mm: tuple[Coordinate, Coordinate, Coordinate] = Field(description="槽板两侧支承面所在平面的板中心")
    center_error_yz_mm: tuple[Length, Length] = Field(description="均质形心与实际重心投影的偏差上限")
    registration_error_yz_mm: tuple[Length, Length] = Field(description="产品相对板的横向和送料向单侧偏移上限")
    width_error_mm: Length = Field(description="槽宽总宽度的对称偏差绝对值")
    depth_error_mm: Length
    clearance_mm: Length = Field(description="避空槽对伸入部分的最小单侧侧隙及底隙")
    queue_gap_mm: Length = Field(description="取件前首件与后件所需轴向分隔，含公差与运动余量")
    min_area_mm2: Length
    lift_mm: Length
    project: Label
    revision: Label
    part_no: Label
    material: Label
    length_mm: Length
    width_mm: Length
    thickness_mm: Length
    channel_widths_mm: list[Length] = Field(min_length=1, max_length=12)
    depth_mm: Length
    pitch_mm: tuple[Length, Length] = Field(description="沿送料、横向的四孔中心距")
    through_mm: Length
    recess_mm: Length
    recess_depth_mm: Length
    min_web_mm: Length
    indexing: FeedIndex | None = Field(default=None, description="双挡销插入后首件独立前移并抬起的对照试算")

    @model_validator(mode="after")
    def dimensions(self):
        _rigid_matrix(self.drive_from_product_mm)
        a, b = self.pitch_mm
        d, web = self.recess_mm, self.min_web_mm
        if (len(set(self.holdback_trials_mm)) != len(self.holdback_trials_mm)
                or len(set(self.channel_widths_mm)) != len(self.channel_widths_mm)
                or self.width_error_mm >= min(self.channel_widths_mm)
                or self.depth_error_mm >= self.depth_mm or self.through_mm >= d
                or min(a-d, b-d, (self.length_mm-a-d)/2, (self.width_mm-b-d)/2,
                       self.thickness_mm-self.recess_depth_mm,
                       self.thickness_mm-self.depth_mm-self.depth_error_mm) < web):
            raise ValueError("require distinct channel widths, positive toleranced cuts and retained stock")
        return self


def _part(q, width, floor_pitch=None):
    a, b = q.pitch_mm
    part = PartSpec(name="FeedSeat", title="双肩支承试板", part_no=q.part_no, material=q.material,
        surface_treatment="试算待核",
        parameters=dict(Length=q.length_mm, Width=q.width_mm, Thick=q.thickness_mm,
                        Channel=width, Depth=q.depth_mm, PitchX=a, PitchY=b,
                        Bore=q.through_mm, Recess=q.recess_mm, RecessDepth=q.recess_depth_mm),
        base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Length", height="Width")),
        features=[dict(feature="pocket", name="Relief", depth="Depth",
                       profile=dict(shape="rect", width="Length", height="Channel"),
                       width_tolerance=dict(lower=-q.width_error_mm, upper=q.width_error_mm)),
                  dict(feature="hole", name="Mounts", type="counterbore", size="Bore", depth="through",
                       counterbore=dict(diameter="Recess", depth="RecessDepth"),
                       pattern=dict(kind="grid", origin=["-PitchX/2", "-PitchY/2"],
                                    nx=2, ny=2, dx="PitchX", dy="PitchY"))],
        references=[dict(name="CS_Mount", origin=[0, 0, 0])])
    if floor_pitch is not None:
        spec = part.model_dump()
        del spec["parameters"]["PitchY"]
        spec["parameters"]["PitchX"] = floor_pitch
        spec["features"][1].update(at="Thick-Depth", pattern=None,
                                   positions=[["-PitchX/2", 0], ["PitchX/2", 0]])
        part = PartSpec.model_validate(spec)
    return part


def _drawing(q, part, resolved, *, section_mm=None, scale="auto", preview=False):
    sheet = DrawingSpec(model=part.name, sheet="A3", part_left_reserve_mm=25, scale=scale,
        views=[dict(type=k) for k in ("front", "top", "left", "iso")],
        sections=[dict(view="front", through=["Relief"]),
                  dict(view="left", at=[part.parameters["PitchX"]/2 if section_mm is None else section_mm])],
        title_block=dict(Project=q.project, revision=q.revision, designer="AI", Quantity="1"),
        notes=["仅供试装复核，禁止加工、采购及运行。", "长向通槽，两侧承托面共面，去毛刺。",
               f"试算槽深 {q.depth_mm} ±{q.depth_error_mm} mm，底部避空。",
               "另核支承压强、紧固、挡料定位、检测及前后件分离。"]).for_ai()
    if resolved.holes[0].at is not None:
        sheet.notes.append("沉孔深度从槽底计，两孔位于槽中心线上。")
    plan = plan_part_drawing(sheet, resolved, frame_left_mm=25)
    if preview:
        from .render_svg import render
        drawing_checks = check_drawing(plan, render(plan, resolved)[1])
    else:
        drawing_checks = check_drawing(plan)
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(
        check_part(resolved)+drawing_checks)


def _intrusion(product, center):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID

    from .learn.locator_walls import _items

    x, y, _ = center
    low, high = _bounds(product)
    if not low[0] < x < high[0]:
        raise ValueError("expected a protrusion below the supporting shoulder")
    clip = BRepPrimAPI_MakeBox(gp_Pnt(*(v-1 for v in low)), gp_Pnt(x, high[1]+1, high[2]+1))
    op = BRepAlgoAPI_Common(product, clip.Shape())
    if not op.IsDone():
        raise ValueError("could not clip the workpiece at the seat plane")
    pieces = [_bounds(s) for s in _items(op.Shape(), TopAbs_SOLID, "Solid")]
    if not pieces:
        raise ValueError("missing solid below the seat")
    return dict(depth_mm=x-low[0], half_width_mm=max(abs(p[1]-y) for span in pieces for p in span),
                regions_mm=pieces)


def _core(q, half, outer, length):
    """Only retain strips present for every registered offset, inside all bore edges."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.channel_export import _solid

    x, y, z = q.support_center_mm
    bottom = x-q.thickness_mm
    base = BRepPrimAPI_MakeBox(gp_Pnt(bottom, y-outer, z-length), gp_Pnt(x, y+outer, z+length))
    relief = BRepPrimAPI_MakeBox(gp_Pnt(x-q.depth_mm+q.depth_error_mm, y-half, z-length-1),
                                gp_Pnt(x+1, y+half, z+length+1))
    return _solid(BRepAlgoAPI_Cut(base.Shape(), relief.Shape()).Shape())


def _common_plate(q, width, floor=False):
    dy, dz = q.registration_error_yz_mm
    return _core(q, (width+q.width_error_mm)/2+dy,
                 (q.width_mm if floor else q.pitch_mm[1]-q.recess_mm)/2-dy, q.length_mm/2-dz)


def _screen(q, work, center, *, floor=False):
    from .learn.feed_bearing import inspect_bearing

    cut = _intrusion(work, q.support_center_mm)
    dy, dz = q.registration_error_yz_mm
    outer = (q.width_mm if floor else q.pitch_mm[1]-q.recess_mm)/2-dy
    length = q.length_mm/2-dz
    bottom_gap = q.depth_mm-q.depth_error_mm-cut["depth_mm"]
    # Every point below the bearing plane must fit, including the outboard
    # portions beyond the plate ends. This sufficient test can reject a local fit.
    rows = []
    for width in sorted(q.channel_widths_mm):
        half = (width+q.width_error_mm)/2+dy
        side = (width-q.width_error_mm)/2-dy-cut["half_width_mm"]
        web = (q.pitch_mm[1]-q.recess_mm-width-q.width_error_mm)/2
        if floor:
            web = min(q.width_mm-width-q.width_error_mm, width-q.width_error_mm-q.recess_mm)/2
        issues = []
        row = dict(width_mm=width, side_mm=side, floor_mm=bottom_gap, shoulder_web_mm=web, issues=issues)
        rows.append(row)
        if min(side, bottom_gap) <= q.clearance_mm+1e-6:
            issues.append("relief_clearance")
        if web < q.min_web_mm or min(length, outer-half) <= 1e-6:
            issues.append("insufficient_land")
        if not issues:
            core = _common_plate(q, width, floor)
            trial = row["common_support"] = inspect_bearing(work, core, center, q.center_error_yz_mm)
            y = q.support_center_mm[1]
            pads = [p["bounds_mm"] for p in trial["patches"]]
            both = any(hi[1] < y for _, hi in pads) and any(lo[1] > y for lo, _ in pads)
            if not both or not trial["supported"] or trial["area_mm2"] < q.min_area_mm2:
                issues.append("support")
    return cut, rows


def _queue(q, work, rear, following, track, upstream):
    from .learn.contact_sweep import contact_sweep
    from .learn.step_pair import _common
    from .learn.translation import check_translation

    a, b = _bounds(work)[0][2], _bounds(rear)[1][2]
    if _bounds(rear)[0][2] >= a:
        raise ValueError("expected queued workpiece behind product along Z")
    members = [rear, following, *upstream]
    gaps = [_bounds(front)[0][2]-_bounds(back)[1][2] for front, back in zip(members, members[1:])]
    if min(gaps) < -1e-6:
        raise ValueError("register each queued piece behind the preceding one along Z")
    origin = (0., 0., 0.)
    rows = []
    for travel in [0., *sorted(q.holdback_trials_mm)]:
        step = (0., 0., -travel)
        moved = {k: _mounted(v, translate(*step)[:3], copy=False)
                 for k, v in (("rear", rear), ("following", following))}
        sweep = check_translation({"product": work}, {**moved, "track": track},
                                  [origin, (q.lift_mm, 0., 0.)], q.queue_gap_mm, 48)
        row = dict(holdback_mm=travel, axial_gap_mm=a-b+travel, lift=sweep)
        rows.append(row)
        if travel:
            # At each boundary only the downstream prefix retreats. A positive
            # volume disproves this split. Zero does not clear the motion path.
            splits = []
            for i, gap in enumerate(gaps):
                end = _mounted(members[i], translate(*step)[:3], copy=False)
                splits.append(dict(moving_count=i+1, stationary_index=i+2,
                                   axial_gap_mm=gap-travel,
                                   endpoint_overlap_mm3=_common(end, members[i+1])))
            row["prefix_boundaries"] = splits
            row["rear_alone_overlap_mm3"] = splits[0]["endpoint_overlap_mm3"]
        if sweep["status"] == "clear" and a-b+travel > q.queue_gap_mm+1e-6:
            # This is diagnostic only. Every unmodelled trailing piece and
            # the upstream stop need their own bound before any withdrawal.
            rails = {}
            for key, part in (("rear", rear), ("following", following)):
                try:
                    rails[key] = contact_sweep(track, part, (0., 0., travel))
                except (ValueError, ArithmeticError, RuntimeError) as exc:
                    rails[key] = dict(status="unresolved", reason=str(exc))
            row["relative_track"] = rails
            if all(v["status"] in {"box_separated", "no_nominal_overlap"} for v in rails.values()):
                break
    return dict(status="hold", first_gap_mm=a-b, trials=rows, motion_authorized=False,
                queued_count=len(members), adjacent_gaps_mm=gaps, lift_and_track_scope="first_two_only",
                pending=["same_revision", "escapement", "upstream_queue", "track_extent_and_contact"])


def trial_feed_seat(q, product, load_proxy, *, floor_pitch=None):
    from .learn.bench_export import _roundtrip
    from .learn.channel_export import export_channel, channel_solid
    from .learn.contact_sweep import contact_sweep
    from .learn.feed_bearing import inspect_bearing
    from .learn.step_change import _difference
    from .learn.step_pair import _common, _require_solid
    from .learn.tripod import _centroid

    def placed(ref):
        return _mounted(_require_solid(load_proxy(ref)), ref.drive_from_proxy_mm[:3])

    work = _mounted(_require_solid(product), q.drive_from_product_mm[:3])
    center = _centroid(work)
    original, rear, following, track = map(placed, (q.original, q.rear, q.following, q.track))
    upstream = [placed(ref) for ref in q.upstream]
    old = inspect_bearing(work, original, center, q.center_error_yz_mm)
    cut, rows = _screen(q, work, center, floor=floor_pitch is not None)
    result = dict(scope="two_shoulders_and_local_queue", status="hold", request=q.model_dump(mode="json"),
                  nominal_volume_center_mm=center, original=old, below_plane=cut, trials=rows,
                  queue=_queue(q, work, rear, following, track, upstream), production_release=False, jobs=[],
                  motion_authorized=False, purchase_authorized=False, native_verified=False,
                  pending=["uniform_material", "tilt_and_flatness", "bearing_pressure", "dynamic_retention",
                           "hardware", "end_stop_and_sensor", "surroundings", "supply", "installation", "cost"])
    suitable = [r for r in rows if not r["issues"]]
    if not suitable:
        return dict(result, reason="no_supported_channel")
    best = max(suitable, key=lambda r: (r["common_support"]["area_mm2"], r["side_mm"]))
    part = _part(q, best["width_mm"], floor_pitch)
    resolved = resolve_part(part)
    spec, rules = _drawing(q, part, resolved)
    result.update(trial_index=rows.index(best), rules=rules)
    if not rules["passed"]:
        return dict(result, reason="drawing_rules")
    proof = export_channel(resolved)
    raw = base64.b64decode(proof["step_base64"])
    saved = _read(raw)
    count = 2 if floor_pitch is not None else 4
    if (sha256(raw).hexdigest() != proof["sha256"] or len(proof["mount_readback"]) != count
            or not _difference(channel_solid(resolved), saved)["same_solid"]):
        raise ValueError("feed seat failed STEP readback")
    x, y, z = q.support_center_mm
    pose = [[0., 0., 1., x-q.thickness_mm], [0., -1., 0., y], [1., 0., 0., z], [0., 0., 0., 1.]]
    plate = _mounted(saved, pose[:3])
    models = dict(Plate=plate, Product=work, Rear=rear, Following=following, Track=track)
    bodies, scene = _roundtrip(models)
    if any(not _difference(v, bodies[k])["same_solid"] for k, v in models.items()):
        raise ValueError("feed station changed on STEP readback")
    bearing = inspect_bearing(bodies["Product"], bodies["Plate"], center, q.center_error_yz_mm)
    if not bearing["supported"] or bearing["area_mm2"]+1e-6 < best["common_support"]["area_mm2"]:
        raise ValueError("nominal support does not contain the guaranteed contact")
    nearby = {k: _common(bodies["Plate"], bodies[k]) for k in ("Rear", "Following", "Track")}
    lift = contact_sweep(bodies["Plate"], bodies["Product"], (-q.lift_mm, 0., 0.))
    issues = []
    if any(nearby.values()):
        issues.append("seat_obstruction")
    if lift["status"] not in {"no_nominal_overlap", "box_separated"}:
        issues.append("withdrawal")
    if result["queue"]["trials"][0]["lift"]["status"] != "clear":
        issues.append("feed_separation")
    assembly = dict(sha256=sha256(scene).hexdigest(), step_base64=base64.b64encode(scene).decode("ascii"),
                    solid_count=len(bodies), drive_from_plate_mm=pose, readback=True)
    result.update(trial=dict(spec=spec, plate=proof, layout=assembly, bearing=bearing, lift=lift,
                             nearby_overlap_mm3=nearby, issues=issues))
    if q.indexing:
        core = _common_plate(q, best["width_mm"], floor_pitch is not None)
        result["indexing"] = inspect_index(q, bodies, upstream, core, center, placed)
    return result
