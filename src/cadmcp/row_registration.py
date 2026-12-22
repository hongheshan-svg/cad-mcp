"""Separate functional module pitch from the registration of two-hole supports."""
import math
from itertools import combinations
from typing import Literal

from pydantic import Field

from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.tripod import Distance
from .module_board import BoardStep, _check_board, measure_end
from .rules import check_part, summarize
from .stepped_joint import _dot, _rigid_matrix

EPS = 1e-5  # numerical coincidence in mm, not a fabrication tolerance


class RegisteredPart(Strict):
    model: Label
    configuration: Label
    native_sha256: Digest
    step: BoardStep


class PatternGauge(Strict):
    part_no: Label
    material: Label
    surface_treatment: Label
    thickness_mm: Distance
    margin_mm: Distance
    min_web_mm: Distance
    built: BoardStep | None = None


class ThreadTrial(Strict):
    basis: Label = Field(description="指定通螺纹及其适用孔组的图样或试验依据")
    size: Label = Field(description="公制螺纹规格，试装板采用 6H 通螺纹")


class PassageTrial(Strict):
    basis: Label
    diameter_mm: Distance
    straight_depth_mm: Distance
    included_angle_deg: Distance = Field(lt=180)
    diameter_deviations_mm: tuple[float, float] = Field(description="图样给出的孔径下偏差、上偏差，mm")


class RowRegistration(Strict):
    basis: Label
    module_sha256: Digest
    saved_parent_sha256: Digest | None = None
    work_seat: RegisteredPart | None = None
    work_contact: RegisteredPart | None = None
    contact_hardware: RegisteredPart | None = None
    contact_thread: ThreadTrial | None = None
    contact_panel: PatternGauge | None = None
    contact_passages: PassageTrial | None = None
    plate: RegisteredPart
    support: RegisteredPart
    support_outward: Literal["+x", "-x", "+y", "-y", "+z", "-z"]
    gauge: PatternGauge | None = None


def _delta(a, b):
    return [x-y for x, y in zip(a, b, strict=True)]


def _direction(a, b):
    length = math.dist(a, b)
    if length < EPS:
        raise ValueError("degenerate row or bore axis")
    return [v/length for v in _delta(a, b)]


def _row(points):
    # Project on the line joining the two farthest instances. Do not rely
    # on instance suffixes, source ordering or a particular world axis.
    a, b = max(combinations(sorted(points), 2), key=lambda pair: math.dist(*(points[i] for i in pair)))
    axis = _direction(points[b], points[a])
    if axis[max(range(3), key=lambda i: abs(axis[i]))] < 0:
        axis = [-v for v in axis]
        a, b = b, a
    origin = points[a]
    offsets = {name: _dot(_delta(point, origin), axis) for name, point in points.items()}
    order = sorted(points, key=offsets.get)
    gaps = [offsets[j]-offsets[i] for i, j in zip(order, order[1:])]
    pitch = math.dist(origin, points[b])/(len(points)-1)
    residual = max(math.dist(_delta(points[key], origin), [v*index*pitch for v in axis])
                   for index, key in enumerate(order))
    uniform = min(gaps) > EPS and residual <= EPS
    return dict(order=order, origin_mm=origin, axis=axis, gaps_mm=gaps, residual_mm=residual,
                span_mm=math.dist(origin, points[b]), pitch_mm=pitch if uniform else None)


def _gauge(spec, count, pitch, pair, diameter, built, project, revision, *, contact=False, column_gap=None):
    # The gauge copies only exit axes, with its own through holes and stock.
    dx, dy, bore = (round(x, 6) for x in (pitch, pair, diameter))
    span = (count-1)*dx
    xs = [(i-(count-1)/2)*dx for i in range(count)]
    params = dict(Pitch=dx, PairGap=dy, Count=count)
    grids = [("Pattern", "-(Count-1)*Pitch/2")]
    if column_gap is not None:
        # Two columns per foot, with an inter-foot gap distinct from the
        # column spacing. Keep the mounting pitch as a driving parameter.
        gap = params["ColumnGap"] = round(column_gap, 6)
        span += gap
        xs = [x+offset for x in xs for offset in (-gap/2, gap/2)]
        grids = [("Left", "-(Count-1)*Pitch/2-ColumnGap/2"), ("Right", "-(Count-1)*Pitch/2+ColumnGap/2")]
    length = span + 2*spec.margin_mm
    width = dy + 2*spec.margin_mm
    web = min(min([dy]+[b-a for a, b in zip(xs, xs[1:])])-bore, spec.margin_mm-bore/2)
    out = dict(length_mm=length, width_mm=width, pitch_mm=dx, pair_pitch_mm=dy,
               bore_mm=bore, web_mm=web, issues=[], production_release=False)
    if web < spec.min_web_mm:
        out["issues"].append("gauge_web")
        return out
    part = PartSpec(name="ContactPanel" if contact else "SupportGauge", part_no=spec.part_no,
                    title="工位接口试装板" if contact else "支撑孔位核对板", material=spec.material,
                    surface_treatment=spec.surface_treatment,
                    parameters=dict(Length=length, Width=width, Thick=spec.thickness_mm, Bore=bore, **params),
                    base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Length",
                                                                                             height="Width")),
                    features=[dict(feature="hole", name=name, type="simple", face="top", size="Bore",
                                   pattern=dict(kind="grid", nx="Count", ny=2, dx="Pitch", dy="PairGap",
                                                origin=[x, "-PairGap/2"])) for name, x in grids])
    out["checks"] = summarize(check_part(resolve_part(part)))
    if not out["checks"]["passed"]:
        out["issues"].append("part_rules")
        return out
    centers = out["centers_mm"] = [[x, y] for x in xs for y in (-dy/2, dy/2)]
    if built is not None:
        out["export_check"] = _check_board(built, length, width, spec.thickness_mm, bore, centers)
        if not out["export_check"]["matched"]:
            out["issues"].append("export_mismatch")
            return out
    note = "仅核对工位接口，禁止承载及投产。" if contact else "仅核对支撑孔位，禁止承载及投产。"
    sheet = DrawingSpec(model=part.name, name=part.name+"_Holes", sheet="A3", orientation="landscape",
                        hole_table=True, title_block=dict(Project=project, revision=revision, designer="AI",
                                                          Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=[note]).for_ai()
    out["job"] = dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload())
    return out


def _project_gauge(gauge, mounts, transverse, matches):
    """Check the rounded grid against the individual STEP exits in assembly coordinates."""
    if "job" not in gauge:
        return
    origin, axis = mounts["origin_mm"], mounts["axis"]
    projected = []
    remaining = list(matches)
    for x, y in gauge["centers_mm"]:
        along = x+mounts["span_mm"]/2
        target = [o+a*along+b*y for o, a, b in zip(origin, axis, transverse, strict=True)]
        candidates = [m for m in remaining if math.dist(m["exit_mm"], target) <= EPS]
        if len(candidates) != 1:
            gauge["issues"].append("gauge_projection")
            del gauge["job"]
            return
        hit, = candidates
        remaining.remove(hit)
        projected.append(dict(plate_face=hit["plate_face"], support=hit["support"],
                              xy_mm=[x+gauge["length_mm"]/2, y+gauge["width_mm"]/2],
                              error_mm=math.dist(hit["exit_mm"], target)))
    gauge["projection"] = projected


def compare_rows(spec, poses, modules, posts, base, plate, support, built, project, revision):
    from .learn.step_pair import _bounds, _common, _mounted, _read
    from .learn.step_shoulders import measure_step_shoulders

    for m in poses.values():
        _rigid_matrix(m)
    issues = []
    work = _row({i: apply(poses[i], (0, 0, 0)) for i in modules})
    if any(math.dist(r[:3], s[:3]) > 1e-8 for i in modules for r, s in
           zip(poses[i][:3], poses[modules[0]][:3])):
        issues.append("module_orientation")
    end = measure_end(support, spec.support_outward)["face"]
    pairs = {i: [apply(poses[i], p) for p in end["centers_mm"]] for i in posts}
    centers = {i: [(a+b)/2 for a, b in zip(*pair)] for i, pair in pairs.items()}
    mounts = _row(centers)
    if work["pitch_mm"] is None or mounts["pitch_mm"] is None:
        issues.append("irregular_row")
    if abs(_dot(work["axis"], mounts["axis"])) < 1-1e-10:
        issues.append("nonparallel_rows")
    different = None if issues else abs(work["pitch_mm"]-mounts["pitch_mm"]) > EPS
    direction = _direction(*pairs[mounts["order"][0]])
    if (abs(_dot(direction, mounts["axis"])) > 1e-8 or
            any(abs(_dot(direction, _direction(*pair))) < 1-1e-10 for pair in pairs.values())):
        issues.append("pair_direction")
    seats = []
    for c in measure_step_shoulders(plate)["candidates"]:
        if len(c["entries_mm"]) == len(c["exits_mm"]) == 1:
            entry = apply(poses[base], c["entries_mm"][0])
            exit_point = apply(poses[base], c["exits_mm"][0])
            seats.append((exit_point, _direction(entry, exit_point), c))
    used, matches, diameters = set(), [], []
    for name in mounts["order"]:
        outward = [_dot(row[:3], end["outward"]) for row in poses[name][:3]]
        if (abs(_dot(outward, mounts["axis"])) > 1e-8 or
                math.dist(outward, [_dot(r[:3], end["outward"]) for r in poses[posts[0]][:3]]) > 1e-8):
            issues.append("seating_plane")
        for point, pilot in zip(pairs[name], end["diameters_mm"], strict=True):
            candidates = [(p, axis, c) for p, axis, c in seats if math.dist(point, p) <= EPS]
            if len(candidates) != 1:
                issues.append("seat_location")
                continue
            p, axis, c = candidates[0]
            if c["shoulder_face"] in used or math.dist(outward, axis) > 1e-8:
                issues.append("seat_axis")
                continue
            used.add(c["shoulder_face"])
            bore = c["bore_diameter_mm"]
            diameters.append(bore)
            if bore <= pilot+EPS or not pilot > 0:
                issues.append("bore_size")
            matches.append(dict(support=name, plate_face=c["shoulder_face"], pilot_center_mm=point,
                                exit_mm=p, error_mm=math.dist(point, p), bore_mm=bore, pilot_mm=pilot))
    if diameters and max(diameters)-min(diameters) > EPS:
        issues.append("mixed_bores")
    overlaps = []
    overlap_checked = not issues
    if overlap_checked:
        post = _read(support)
        shapes = {base: _mounted(_read(plate), poses[base][:3]),
                  **{i: _mounted(post, poses[i][:3]) for i in posts}}
        bounds = {k: _bounds(v) for k, v in shapes.items()}
        for i, j in combinations(shapes, 2):
            if any(a > d or c > b for a, b, c, d in zip(*bounds[i], *bounds[j])):
                continue
            volume = _common(shapes[i], shapes[j])
            if volume > 1e-6:
                overlaps.append(dict(parts=[i, j], volume_mm3=volume))
        if overlaps:
            issues.append("support_overlap")
    result = dict(modules=work, supports=mounts, different_pitch=different, matches=matches,
                  issues=list(dict.fromkeys(issues)), overlaps=overlaps, overlap_checked=overlap_checked,
                  thread_verified=False,
                  installation_verified=False, production_release=False)
    if spec.gauge and not issues:
        result["gauge"] = _gauge(spec.gauge, len(posts), mounts["pitch_mm"], math.dist(*pairs[posts[0]]),
                                 diameters[0], built, project, revision)
        _project_gauge(result["gauge"], mounts, direction, matches)
    return result
