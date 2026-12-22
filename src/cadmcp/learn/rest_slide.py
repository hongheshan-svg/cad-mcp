"""Size a rear carriage and a two-tip overhanging arm from a four-hole STEP block."""
from __future__ import annotations

import math
from itertools import product
from pathlib import Path

from pydantic import Field, model_validator

from ..bore_web import counterbore_webs
from ..drawing_delivery import Label
from ..guide_screw_check import RouteExport
from ..ir import AssemblySpec, PartSpec
from ..ir.common import Strict
from ..ir.resolve import resolve_part
from .slide_fixings import SlideFixings, place_fixings, screen_fixings
from .step_pair import _bounds, _common, _mounted
from .tripod import Distance


class PadRefit(Strict):
    """Re-screen one seat with the original clamp points, force bands and selected stroke."""
    model: Label
    basis: Label
    pitch_mm: Distance
    x_pitch_mm: Distance
    pad_diameter_mm: Distance
    relative_x_error_mm: float = Field(strict=True, ge=0, le=10000, allow_inf_nan=False)


class SlideTrial(Strict):
    """Co-registered block and rail in millimetres, rail along Z, block mount facing +Y."""
    basis: Label
    block: RouteExport
    rail: RouteExport
    arm_model: str = Field(pattern="^[A-Za-z][A-Za-z0-9_]{0,48}$")
    plate_model: str = Field(pattern="^[A-Za-z][A-Za-z0-9_]{0,48}$")
    arm_no: Label
    plate_no: Label
    rear_faces_mm: list[Distance] = Field(min_length=1, max_length=16, description="支承面中心至滑块安装面的 Y 距离")
    joint_pitches_mm: list[Distance] = Field(min_length=1, max_length=16)
    plate_height_mm: Distance
    plate_thickness_mm: Distance
    minimum_web_mm: Distance
    rear_gap_mm: Distance
    rail_top_mm: Distance = Field(description="固定导轨顶面相对支承面的高度")
    end_reserve_mm: Distance
    fixings: SlideFixings | None = None
    refit: PadRefit | None = None
    drive_projection_mm: Distance | None = Field(None, description="驱动连接件高出压臂顶面的最大高度，含自身误差。仅筛限高")

    @model_validator(mode="after")
    def unique(self):
        if self.refit and not (self.fixings and self.drive_projection_mm):
            raise ValueError("seat refit requires fixings and drive projection")
        if (self.arm_model.casefold() == self.plate_model.casefold()
                or self.arm_no.casefold() == self.plate_no.casefold()
                or self.block.native_sha256 == self.rail.native_sha256 or self.block.sha256 == self.rail.sha256
                or Path(self.block.native).name.casefold() == Path(self.rail.native).name.casefold()):
            raise ValueError("ambiguous slide components")
        return self


def block_pattern(block, diameter_mm=3.):
    """Recover the four smooth bores, joining split cylindrical faces by axis."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS
    from .step_access import _cylinder
    from .step_wall_distance import _items

    low, high = _bounds(block)
    face = high[1]
    radius = diameter_mm/2
    bores = set()
    for item in _items(block, TopAbs_FACE, TopoDS.Face):
        surface = BRepAdaptor_Surface(item)
        if surface.GetType() != GeomAbs_Cylinder or item.Orientation() != TopAbs_REVERSED:
            continue
        cyl = surface.Cylinder()
        if abs(cyl.Axis().Direction().Y()) < 1-1e-10 or abs(cyl.Radius()-radius) > 1e-5:
            continue
        bottom, top = _bounds(item)
        if abs(top[1] - face) <= 1e-5:
            bores.add(tuple(round(v, 6) for v in (cyl.Location().X(), cyl.Location().Z(), face-bottom[1])))
    xs, zs, depths = ({v[i] for v in bores} for i in range(3))
    if (len(bores) != 4 or len(xs) != 2 or len(zs) != 2 or len(depths) != 1
            or abs(sum(xs)) > 1e-5 or abs(sum(zs)) > 1e-5 or min(depths) <= 0):
        raise ValueError(f"expected a centred rectangular pattern of four equal Ø{diameter_mm:g} bores on +Y")
    for x, z, depth in bores:
        def volume(radius):
            return _common(block, _cylinder((x, face, z), (0, -1, 0), radius, 0, depth))
        if volume(radius) > 1e-6 or not math.isclose(
                volume(radius+.1), math.pi*((radius+.1)**2-radius**2)*depth, abs_tol=1e-5):
            raise ValueError("incomplete slide bore or surrounding material")
    return dict(face_y_mm=face, bounds_mm=[low, high], half_x_mm=max(xs), half_z_mm=max(zs),
                bore_depth_mm=min(depths), thread_verified=False)


def _plate(study, pattern, width, material, pitch):
    x, z = pattern["half_x_mm"], pattern["half_z_mm"]
    return PartSpec(name=study.plate_model, part_no=study.plate_no, title="竖向滑块接板", material=material,
                    base=dict(type="extrude", profile=dict(shape="rect", width=width, height=study.plate_height_mm),
                              thickness=study.plate_thickness_mm),
                    features=[dict(feature="hole", name="Mounts", face="top", type="counterbore", size=3.4,
                                   depth="through", counterbore=dict(diameter=6, depth=5.2),
                                   positions=[[u, v] for u in (-x, x) for v in (-z, z)]),
                              dict(feature="hole", name="Taps", face="front", type="tapped", size="M3",
                                   depth=8, thread_depth=6, positions=[[u, study.plate_thickness_mm/2]
                                                                    for u in (-pitch/2, pitch/2)])])


def _joint(study, pattern, head):
    width = head["parameters"]["Length"]
    web = head["parameters"]["BaseT"]
    x, z = pattern["half_x_mm"], pattern["half_z_mm"]
    t = study.plate_thickness_mm
    if min(width/2-x-3, study.plate_height_mm/2-z-3, web-3.5, t-5.2, t/2-3,
           2*x-6, 2*z-6) < study.minimum_web_mm:
        return None, []
    options = []
    for pitch in sorted(set(study.joint_pitches_mm), reverse=True):
        if min(pitch-6, width/2-pitch/2-3) < study.minimum_web_mm:
            options.append(dict(pitch_mm=pitch, rejected_by=["arm_web"]))
            continue
        plate = _plate(study, pattern, width, head["material"], pitch)
        walls = counterbore_webs(resolve_part(plate))
        if len(walls) != 8:
            raise ValueError("missing cross-bore measurements")
        wall = min(w["wall_mm"] for w in walls)
        # Also bound the nominal tapped major diameter against the full
        # counterbore, independent of the smaller pilot and through opening.
        major = math.hypot(abs(x-pitch/2), max(0., study.plate_height_mm/2-z-6))-4.5
        reasons = ["cross_web"] if min(wall, major) < study.minimum_web_mm else []
        options.append(dict(pitch_mm=pitch, pilot_web_mm=wall, major_web_bound_mm=major, rejected_by=reasons))
        if not reasons:
            return plate, options
    return None, options


def _arm(head, study, front, rear, tip_y, pitch):
    local_y = (front+rear)/2
    part = PartSpec.model_validate(head)
    part.name, part.part_no, part.title = study.arm_model, study.arm_no, "侧伸双点压臂"
    part.parameters["Width"] = rear-front
    for boss in part.features:
        boss.profile.center = (boss.profile.center[0], local_y-tip_y)
    taps_y = local_y - (rear - study.plate_thickness_mm/2)
    raw = part.model_dump(mode="json", exclude_none=True)
    raw["features"].append(dict(feature="hole", name="ArmSeats", face="bottom", type="counterbore",
                                size=3.4, depth="through", counterbore=dict(diameter=6, depth=3.5),
                                positions=[[u, taps_y] for u in (-pitch/2, pitch/2)]))
    return PartSpec.model_validate(raw)


def _assembly(trial, study, pattern, rear, arm_y, rail_z, seat_z, arm, plate, screw):
    bare = trial["assembly"]
    parts = [c for c in bare["components"] if c["id"] != "Head"]
    z = trial["mount"]["raised_head_mm"][2]
    center = z - trial["web_mm"] - study.plate_height_mm/2
    rail_y = rear + pattern["face_y_mm"]
    for key, source, xyz, angles in [
        ("Arm", "part:"+study.arm_model, [0, arm_y, z], [180, 0, 0]),
        ("Plate", "part:"+study.plate_model, [0, rear, center], [-90, 0, 180]),
        ("Block", "file:"+Path(study.block.native).name, [0, rail_y, center], [0, 0, 180]),
        ("Rail", "file:"+Path(study.rail.native).name, [0, rail_y, rail_z+seat_z], [0, 0, 180]),
    ]:
        parts.append(dict(id=key, source=source, place=dict(mode="fixed", offset=xyz, rotate=angles)))
    if screw:
        place_fixings(parts, arm, plate, screw)
    spec = AssemblySpec(name=bare["name"]+("Fastened" if screw else "Slide"),
                        part_no=bare["part_no"]+("-F" if screw else "-S"),
                        title=bare["title"].removesuffix("抬升试装")+"导轨试装", components=parts)
    return spec.model_dump(mode="json", exclude_none=True)


def _drive_clearance(travel, projection):
    """Do not silently change the stroke of an existing drawing task."""
    ceiling = travel["ceiling_limit_mm"]
    trials = []
    for row in travel["options"]:
        margin = ceiling-row["stroke_mm"]-projection
        failures = list(row["rejected_by"])
        if margin < 0:
            failures.append("drive_overhead")
        trials.append(dict(stroke_mm=row["stroke_mm"], margin_mm=margin, rejected_by=failures))
    return dict(projection_mm=projection, selected_stroke_mm=travel["selected_mm"],
                selected_margin_mm=ceiling-travel["selected_mm"]-projection,
                lower_mm=travel["minimum_lift_mm"], upper_mm=ceiling-projection,
                trials=trials, installation_verified=False)


def _drive_trials(clamp, assemblies, study):
    """Static action on the head, opposite the two loads applied to the product."""
    bands = [b["force_n"] for b in clamp.get("statics", {}).get("bands", []) if b["contained"]]
    if not bands:
        return []
    trial = clamp["trial"]
    share, error = trial["max_tip_share"], trial["position_error_mm"]
    points = clamp["points_xy_mm"]
    rows = []
    for assembly in assemblies:
        moving = ["Arm", "Plate", "Block"]
        if study.fixings:
            moving += ["ArmBolt1", "ArmBolt2", *(f"PlateBolt{i}" for i in range(1, 5))]
        components = {c["id"]: c["place"]["offset"] for c in assembly["components"] if c["id"] in moving}
        # Right-handed local axes (world Z, X, Y). Origin on the rail mounting
        # plane at block height. This is not a manufacturer's moment datum.
        x, y, z = components["Block"]
        frame = [[0, 0, 1, -z], [1, 0, 0, -x], [0, 1, 0, -y], [0, 0, 0, 1]]
        tip = study.plate_height_mm/2-clamp["tip_height_mm"]
        for band in bands:
            static = dict(acceleration_x_m_s2=0., drag_x_N=0., couple_Nmm=[0., 0., 0.])
            states = [dict(case="unloaded", external=[], **static)]
            # Enclose radial placement error by a square. Each moment component
            # is multi-affine in total force, force split and common offset.
            corners = product(sorted(set(band)), sorted({share, 1-share}),
                              sorted({-error, error}), sorted({-error, error}))
            for total, left, dx, dy in corners:
                external = [dict(at_mm=[tip, u-x+dx, v-y+dy], force_N=[total*w, 0., 0.])
                            for (u, v), w in zip(points, [left, 1-left], strict=True)]
                states.append(dict(case=f"press_{len(states)}", external=external, **static))
            rows.append(dict(assembly=assembly["name"], moving_ids=moving,
                             moving_from_assembly_mm=frame, force_band_N=band, states=states,
                             difference_from="unloaded", includes_fixings=study.fixings is not None,
                             basis=trial["basis"], static_trial=True, production_release=False))
    return rows


def plan_slide(project, result, study, block, rail):
    """Compare candidate pitches and rear offsets. Leave the original clamp plan unchanged."""
    from ..station_support import _drawing

    output = dict(basis=study.basis, status="hold", production_release=False, thread_verified=False,
                  retention_verified=False, load_verified=False, stroke_verified=False, actuation_authorized=False,
                  trial_jobs=[], assemblies=[])
    if not result.get("service_trials"):
        return dict(output, reason="no_raised_pose")
    clamp = result["clamp"]
    if study.drive_projection_mm is not None:
        clearance = output["drive_clearance"] = _drive_clearance(clamp["travel"], study.drive_projection_mm)
        if clearance["selected_margin_mm"] < 0:
            return dict(output, reason="drive_overhead")
    travel = clamp["trial"]["travel"]
    jobs = {j["part"]["name"]: j["part"] for j in result["trial_jobs"]}
    head = jobs[clamp["trial"]["model"]]
    names = [*jobs, result["guide_screw"]["part"]["name"], study.arm_model, study.plate_model]
    codes = [j["part_no"] for j in jobs.values()] + [result["guide_screw"]["part"]["part_no"],
                                                    study.arm_no, study.plate_no]
    if study.fixings:
        names.append(study.fixings.prefix)
        codes.append(study.fixings.part_no)
    if any(len({s.casefold() for s in group}) != len(group) for group in (names, codes)):
        raise ValueError("duplicate slide part identifier")
    pattern = block_pattern(block)
    lo, hi = pattern["bounds_mm"]
    rail_low, rail_high = _bounds(rail)
    rail_z = study.rail_top_mm - rail_high[2]
    plate, options = _joint(study, pattern, head)
    output.update(pattern=pattern, rail_bounds_mm=[rail_low, rail_high], joint_options=options)
    if not plate:
        return dict(output, reason="joint_web")
    pitch = options[-1]["pitch_mm"]
    web = head["parameters"]["BaseT"]
    delta = travel["lift_error_mm"]
    lift = clamp["travel"]["selected_mm"]
    origin_z = [c["head_rx180_translation_mm"][2] for c in clamp["contacts"]]
    low = min(origin_z)-web-study.plate_height_mm/2
    high = max(origin_z)-web-study.plate_height_mm/2+lift+delta
    end_gaps = [low+lo[2]-rail_z-rail_low[2], study.rail_top_mm-high-hi[2]]
    output.update(end_gaps_mm=end_gaps)
    if (min(end_gaps) < study.end_reserve_mm or study.rail_top_mm+travel["fixed_gap_mm"] > travel["overhead_z_mm"]
            or max(hi[2], -lo[2]) > study.plate_height_mm/2 or rail_high[1] >= pattern["face_y_mm"]):
        return dict(output, reason="rail_limits")
    if _common(block, rail) > 1e-6 or _common(rail, block) > 1e-6:
        return dict(output, reason="reference_overlap")
    # The original export pose need not lie on the assembled stroke. Sample
    # both stops and intermediate positions without implying a continuous fit.
    samples = output["rail_samples"] = []
    for dz in sorted({origin-web-study.plate_height_mm/2-rail_z+shift for origin in origin_z
                      for shift in (0., lift/4, lift/2, 3*lift/4, lift-delta, lift, lift+delta)}):
        moved = _mounted(block, [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, dz]])
        overlap = _common(moved, rail)
        samples.append(dict(relative_z_mm=dz, overlap_mm3=overlap))
        if overlap > 1e-6:
            return dict(output, reason="slide_overlap")
    from .guide_travel import check_guide_travel

    output["guide_travel"] = check_guide_travel(block, rail, samples[0]["relative_z_mm"],
                                                samples[-1]["relative_z_mm"], study.end_reserve_mm)
    if not output["guide_travel"]["continuous_nonpenetration"]:
        return dict(output, reason="guide_travel_unresolved")
    tip_y = clamp["points_xy_mm"][0][1]
    front = tip_y-head["parameters"]["Width"]/2
    half_x = head["parameters"]["Length"]/2
    rear_edge = max(jobs[item["task"]["model"]]["parameters"]["Width"]/2 for item in result["results"])
    gap = travel["fixed_gap_mm"]
    e = clamp["trial"]["position_error_mm"]
    positions = output["offset_options"] = []
    for rear in sorted(set(study.rear_faces_mm)):
        inner = rear-study.plate_thickness_mm
        reasons = []
        if inner-rear_edge-e < study.rear_gap_mm or inner < tip_y+head["parameters"]["Width"]/2:
            reasons.append("rear_gap")
        # Conservative outer boxes for the moving web, vertical plate, block and fixed rail.
        axis_y = rear + pattern["face_y_mm"]
        envelopes = [((-half_x, front, min(origin_z)-web), (half_x, rear, max(origin_z)+lift+delta)),
                     ((-half_x, inner, low-study.plate_height_mm/2), (half_x, rear, high+study.plate_height_mm/2)),
                     ((-hi[0], rear, low+lo[2]), (-lo[0], axis_y-lo[1], high+hi[2])),
                     ((-rail_high[0], axis_y-rail_high[1], rail_z+rail_low[2]),
                      (-rail_low[0], axis_y-rail_low[1], study.rail_top_mm))]
        for box in travel["keepouts"]:
            if any(math.hypot(*(max(0., a-d, c-b) for a, b, c, d in zip(
                    lower, upper, box["low_mm"], box["high_mm"], strict=True))) < gap+e for lower, upper in envelopes):
                reasons.append("keepout:"+box["name"])
        positions.append(dict(rear_mm=rear, gap_mm=inner-rear_edge-e, rejected_by=reasons))
        if not reasons:
            break
    else:
        return dict(output, reason="no_rear_space")
    arm = _arm(head, study, front, rear, tip_y, pitch)
    screw = None
    if study.fixings:
        output["fixings"], screw = screen_fixings(study, arm, plate, pattern)
        if not screw:
            return dict(output, reason=output["fixings"]["reason"])
    proposals = []
    for part, note in ((arm, "双凸台朝下，沉孔在背面。"), (plate, "上端两处螺纹待核承载及防松。")):
        job, checks = _drawing(project, part, ["仅供几何试验，禁止投产。", note], 2, sections="auto",
                               left_reserve_mm=32)
        output.setdefault("checks", []).append(checks)
        if not checks["passed"]:
            return dict(output, reason="drawing_checks")
        proposals.append(job)
    assemblies = []
    for trial in result["service_trials"]:
        seat = jobs[trial["assembly"]["components"][0]["source"].split(":", 1)[1]]["parameters"]
        assemblies.append(_assembly(dict(trial, web_mm=web), study, pattern, rear, (front+rear)/2,
                                    rail_z, seat["BaseT"]+seat["PadH"], arm, plate, screw))
    return dict(output, reason="trial_candidate", joint_pitch_mm=pitch, rear_face_mm=rear,
                trial_jobs=proposals, assemblies=assemblies, drive_trials=_drive_trials(clamp, assemblies, study))
