"""Compare swept service envelopes in a hash-bound, flat assembly pose."""
import math
from pathlib import Path
from typing import Annotated

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.common import Strict
from ..screw_geometry import ScrewGeometry
from ..stepped_joint import _dot, _rigid_matrix, _unit
from .service_routes import screen_following_driver
from .step_pair import _bounds, _common, _cross, _mounted, _volume
from .step_scene import EPS, _StepSources, _enclosing_box
from .tripod import Coordinate, Distance


class ToolHandle(Strict):
    radius_mm: Distance
    length_mm: Distance


class ServiceLimit(Strict):
    """Free space satisfies dot(normal, world_position_mm) <= limit_mm."""
    name: Label
    normal: tuple[Coordinate, Coordinate, Coordinate]
    limit_mm: Coordinate

    @model_validator(mode="after")
    def unit_normal(self):
        _unit(self.normal)
        return self


class RegisteredScrews(Strict):
    basis: Label
    structure: str = Field(min_length=1, max_length=2048)
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    exports: list[RouteExport] = Field(min_length=2, max_length=64)
    screws: list[Label] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_sources(self):
        if (len(set(self.screws)) != len(self.screws)
                or len({(e.native_sha256, e.configuration) for e in self.exports}) != len(self.exports)):
            raise ValueError("duplicate export or occurrence")
        return self


class ScrewRouteStudy(RegisteredScrews):
    measured_profile: ScrewGeometry | None = Field(
        None, description="同一原生文件和构型的实测螺钉轮廓。提供时按头顶和杆端还原轴线并与 STEP 核对")
    head_diameter_mm: Distance
    overall_length_mm: Distance
    driver_radius_mm: Distance
    driver_length_mm: Distance
    handle: ToolHandle | None = None
    limits: list[ServiceLimit] = Field(default_factory=list, max_length=16)
    required_gap_mm: Distance
    straight_stroke_mm: Distance
    pulls_mm: list[Distance] = Field(min_length=1, max_length=32)
    side_mm: Distance
    azimuths_deg: list[Annotated[float, Field(strict=True, ge=0, lt=360, allow_inf_nan=False)]] = Field(
        min_length=1, max_length=16, description="绕头顶指向杆端的轴线，从返回的 zero_axis 向 quarter_axis 转动。默认从局部 +X 向 +Y")

    @model_validator(mode="after")
    def bounded(self):
        if any(len(set(seq)) != len(seq) for seq in (self.pulls_mm, self.azimuths_deg,
                                                    [p.name for p in self.limits])):
            raise ValueError("duplicate export, occurrence or trial")
        if not self.overall_length_mm <= min(self.pulls_mm) <= max(self.pulls_mm) <= self.straight_stroke_mm:
            raise ValueError("expected full withdrawal before side transfer")
        if len(self.screws)*len(self.pulls_mm)*len(self.azimuths_deg) > 512:
            raise ValueError("reduce the route trial grid")
        return self


def flat_parts(snapshot, configuration, assembly_sha256):
    """Require the root and every unsuppressed child to agree in both readback lists."""
    if (snapshot.get("ok") is not True or snapshot.get("suppressed") != []
            or snapshot.get("configuration") != configuration):
        raise ValueError("expected a resolved unsuppressed assembly in the requested configuration")
    rows, locations, digests = snapshot["native"], snapshot["locations"], snapshot["native_sha256"]
    if (not isinstance(rows, list) or not isinstance(locations, list) or not isinstance(digests, dict)
            or not 2 <= len(locations) <= 128 or len(rows) != len(locations)+1):
        raise ValueError("incomplete or oversized structure")
    root, = [row for row in rows if row["path"] == []]
    assembly, config = root["definition"].rsplit("|", 1)
    if config != configuration or digests[assembly] != assembly_sha256:
        raise ValueError("assembly identity mismatch")
    children = {}
    for item in rows:
        if item is root:
            continue
        path = item["path"]
        if not isinstance(path, list) or len(path) != 1 or not isinstance(path[0], str) or not path[0].strip():
            raise ValueError("expected a flat assembly")
        if path[0] in children:
            raise ValueError("duplicate instance")
        children[path[0]] = item["definition"]
    used = {assembly}
    parts = {}
    for location in locations:
        path = location["path"]
        if not isinstance(path, list) or len(path) != 1 or children.pop(path[0]) != location["definition"]:
            raise ValueError("inconsistent occurrence pose")
        native, config = location["definition"].rsplit("|", 1)
        if Path(native).suffix.lower() != ".sldprt":
            raise ValueError("expected native part")
        used.add(native)
        parts[path[0]] = (native, config, _rigid_matrix(location["matrix_mm"]))
    if used != set(digests):
        raise ValueError("native files differ from captured structure")
    return assembly, parts


def registered_parts(snapshot, study):
    assembly, parts = flat_parts(snapshot, study.configuration, study.assembly_sha256)
    expected = {(native, config, snapshot["native_sha256"][native]) for native, config, _ in parts.values()}
    if expected != {(e.native, e.configuration, e.native_sha256) for e in study.exports}:
        raise ValueError("export coverage differs from captured structure")
    if not set(study.screws) <= parts.keys():
        raise ValueError("screw instance not in assembly")
    return assembly, parts


def _check_cylinder(solid, radius, length):
    from .step_access import _cylinder

    lo, hi = _bounds(solid)
    if math.dist(lo, (-radius, -radius, 0)) > EPS or math.dist(hi, (radius, radius, length)) > EPS:
        raise ValueError("unexpected screw origin, diameter or length")
    # A box with the same extents is not contained in the circular sweep.
    envelope = _cylinder((0, 0, 0), (0, 0, 1), radius, 0, length)
    volume = _common(solid, envelope)
    if not math.isfinite(volume) or abs(volume-_volume(solid)) > EPS:
        raise ValueError("screw exceeds radial envelope")


def _check_envelope(solid, radius, length):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE
    from .locator_walls import _items

    _check_cylinder(solid, radius, length)
    # A reversed fastener can have the same box and volume. Require a full
    # circular rim at the declared head face, allowing split STEP edges.
    rim = []
    angle = 0.
    for edge in _items(solid, TopAbs_EDGE, "Edge"):
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() != GeomAbs_Circle:
            continue
        circle = curve.Circle()
        if (math.hypot(*circle.Location().Coord()) <= EPS and abs(circle.Radius()-radius) <= EPS
                and math.hypot(*circle.Axis().Direction().Coord()[:2]) <= EPS
                and not any(edge.IsSame(old) for old in rim)):
            rim.append(edge)
            angle += curve.LastParameter()-curve.FirstParameter()
    if abs(angle-math.tau) > EPS:
        raise ValueError("expected a complete circular head rim at local Z=0")


def _axes(inward):
    """Project the least parallel positive coordinate axis, resolving ties in XYZ order."""
    minimum = min(map(abs, inward))
    i = next(j for j, v in enumerate(inward) if abs(v) <= minimum+1e-9)
    reference = [float(i == j)-v*inward[i] for j, v in enumerate(inward)]
    norm = math.hypot(*reference)
    zero = [v/norm for v in reference]
    return zero, _cross(inward, zero)


def _profile_frame(solid, study, digest):
    from .screw_substitution import _compare_profiles, _step_faces

    native = study.measured_profile
    exported = ScrewGeometry(sha256=digest, configuration=native.configuration, faces=_step_faces(solid))
    comparison = _compare_profiles(native, exported)
    dims = comparison["dimensions"]
    start, inward = dims["local_top_mm"], dims["local_inward"]
    # The head rim can be smaller than the shaft-side head diameter due to a
    # bevel or round. Check containment of the entire solid in the measured frame.
    transform = [[*axis, -_dot(axis, start)] for axis in (*_axes(inward), inward)]
    _check_cylinder(_mounted(solid, transform), study.head_diameter_mm/2, study.overall_length_mm)
    return dict(comparison, step_sha256=digest)


def _site_frame(pose, profile):
    if profile is None:
        x, y, inward, origin = map(list, zip(*pose))
    else:
        dims = profile["dimensions"]
        origin = [_dot(row, [*dims["local_top_mm"], 1.]) for row in pose]
        axis = [_dot(row[:3], dims["local_inward"]) for row in pose]
        inward = [v/math.hypot(*axis) for v in axis]
        x, y = _axes(inward)
    return origin, [-v for v in inward], x, y


def _extent(study, origin, outward, side, pull, normal):
    """Furthest point along a unit normal over both segments, including the shared corner."""
    bands = [("screw", -study.overall_length_mm, 0., study.head_diameter_mm/2),
             ("driver", 0., study.driver_length_mm, study.driver_radius_mm)]
    if study.handle:
        bands.append(("handle", study.driver_length_mm, study.driver_length_mm+study.handle.length_mm,
                      study.handle.radius_mm))
    axial = _dot(normal, outward)
    radial = math.hypot(normal[1]*outward[2]-normal[2]*outward[1],
                        normal[2]*outward[0]-normal[0]*outward[2],
                        normal[0]*outward[1]-normal[1]*outward[0])
    motion = max(0., pull*axial, pull*axial+_dot(normal, side))
    reach, name = max((max(start*axial, end*axial)+radius*radial, name)
                      for name, start, end, radius in bands)
    return _dot(normal, origin)+motion+reach, name


def limit_clearance(study, origin, outward, side, pull):
    nearest = None
    for plane in study.limits:
        value, name = _extent(study, origin, outward, side, pull, plane.normal)
        gap = plane.limit_mm-value
        if nearest is None or gap < nearest["minimum_mm"]:
            nearest = dict(plane=plane.name, component=name, minimum_mm=gap)
    return nearest


def _clearances(direction):
    return {row["pull_mm"]: min(row["minimum_mm"], direction["exit_bound"]["min_margin_mm"])
            for row in direction["options"] if not row["rejected_by"]}


def _common_moves(sites):
    """Match actual vectors, not local angle labels. Never move two screws at once."""
    first = sites[0]
    choices = []
    for direction in first["directions"]:
        moves = []
        for site in sites:
            same = [d for d in site["directions"] if math.dist(d["side_mm"], direction["side_mm"]) < 1e-8]
            if len(same) != 1 or math.dist(first["outward"], site["outward"]) > 1e-10:
                break
            clearances = _clearances(same[0])
            if not clearances:
                break
            moves.append((site["screw"], same[0]["azimuth_deg"], clearances))
        if len(moves) != len(sites):
            continue
        fixed = set.intersection(*(set(c) for _, _, c in moves))
        shared = [dict(pull_mm=pull, clearance_mm=min(c[pull] for _, _, c in moves))
                  for pull in sorted(fixed)]
        by_site = []
        for screw, angle, c in moves:
            best = max(c.values())
            pull = min(v for v in c if c[v] >= best-EPS)
            by_site.append(dict(screw=screw, azimuth_deg=angle, pull_mm=pull, clearance_mm=c[pull]))
        choices.append(dict(outward=first["outward"], side_mm=direction["side_mm"],
                            same_pull=shared, individual_pulls=by_site))
    return choices


def check_routes(study, parts, paths):
    from .step_side_exit import _projection

    sources = _StepSources()
    shapes = {}
    radius = study.head_diameter_mm/2
    tool_radius = max(radius, study.driver_radius_mm, study.handle.radius_mm if study.handle else 0.)
    checked = set()
    profile = None
    if study.measured_profile:
        measured = study.measured_profile
        matches = {(e.native, e.configuration) for e in study.exports
                   if (e.native_sha256, e.configuration) == (measured.sha256.lower(), measured.configuration)}
        if {parts[screw][:2] for screw in study.screws} != matches:
            raise ValueError("measured profile does not match every screw file and configuration")
    for name, (native, config, pose) in parts.items():
        key = paths[native, config]
        solid = sources[key]
        if name in study.screws and key not in checked:
            if study.measured_profile:
                profile = _profile_frame(solid, study, key[1])
            else:
                _check_envelope(solid, radius, study.overall_length_mm)
            checked.add(key)
        shapes[name] = _mounted(solid, pose[:3], copy=False)
    sites = []
    for screw in study.screws:
        pose = parts[screw][2][:3]
        origin, outward, zero, quarter = _site_frame(pose, profile)
        obstacles = {name: s for name, s in shapes.items() if name != screw}
        boxes = {name: _enclosing_box(s) for name, s in obstacles.items()}
        options = []
        axial_cache = {}
        for angle in study.azimuths_deg:
            theta = math.radians(angle)
            side = [study.side_mm*(a*math.cos(theta)+b*math.sin(theta)) for a, b in zip(zero, quarter)]
            result = screen_following_driver(
                obstacles, origin, outward, side, head_radius=radius, overall_length=study.overall_length_mm,
                driver_radius=study.driver_radius_mm, driver_length=study.driver_length_mm,
                handle=study.handle, straight_stroke=study.straight_stroke_mm, pulls=study.pulls_mm,
                _axial_cache=axial_cache)
            exit_bound = _projection(boxes, origin, side, tool_radius)
            for row in result["options"]:
                rejected = [k for k, v in row.items() if isinstance(v, dict)
                            and (v["contacts"] or v["minimum_mm"] < study.required_gap_mm)]
                limit = limit_clearance(study, origin, outward, side, row["pull_mm"])
                if limit:
                    row["limit"] = limit
                    row["minimum_mm"] = min(row["minimum_mm"], limit["minimum_mm"])
                    if limit["minimum_mm"] < study.required_gap_mm:
                        rejected.append("station_limit")
                if not exit_bound["beyond_all"] or exit_bound["min_margin_mm"] < study.required_gap_mm:
                    rejected.append("exit_plane")
                row["rejected_by"] = rejected
            options.append(dict(azimuth_deg=angle, exit_bound=exit_bound, **result))
        eligible = [dict(azimuth_deg=opt["azimuth_deg"], pull_mm=pull, clearance_mm=gap)
                    for opt in options for pull, gap in _clearances(opt).items()]
        best = max((r["clearance_mm"] for r in eligible), default=0.)
        candidate = min((r for r in eligible if r["clearance_mm"] >= best-EPS),
                        key=lambda r: r["pull_mm"], default=None)
        if candidate:
            move = next(opt["side_mm"] for opt in options if opt["azimuth_deg"] == candidate["azimuth_deg"])
            candidate["swept_bounds_mm"] = [
                [sign*_extent(study, origin, outward, move, candidate["pull_mm"], normal)[0]
                 for normal in ((sign, 0, 0), (0, sign, 0), (0, 0, sign))]
                for sign in (-1, 1)]
        sites.append(dict(screw=screw, origin_mm=origin, outward=outward, directions=options,
                          zero_axis=zero, quarter_axis=quarter,
                          candidate=candidate, obstacle_count=len(boxes)))
    return dict(status="hold", geometry_only=True, production_release=False, service_authorized=False,
                purchase_authorized=False, export_correspondence_verified=False,
                structure_sha256=study.structure_sha256, configuration=study.configuration, basis=study.basis,
                limits=[limit.model_dump(mode="json") for limit in study.limits],
                assembly_sha256=study.assembly_sha256, required_gap_mm=study.required_gap_mm,
                sites=sites, handle_included=study.handle is not None, profile_comparison=profile,
                common_moves=_common_moves(sites),
                missing_routes=[s["screw"] for s in sites if not s["candidate"]],
                pending=["initial_joint", "tool_engagement", "retention", "external_machine", "tolerances"])
