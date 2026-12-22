"""Offline review of registered STEP occurrences against an independent mounting schedule."""
import argparse
from collections import OrderedDict
import hashlib
import json
import math
from itertools import combinations
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..ir.assembly import MountingSite
from ..withdrawal_search import WithdrawalSearch
from ..spacer_fit import SpacerFit
from ..pilot_comparison import PilotComparison, SiteID, compare_pilots
from ..ir.assembly_resolve import apply
from .step_pair import _common, _cross, _mounted, _read, _travel_box, _volume
from .step_shoulders import (_LIMIT, _blind_pilots, _complementary, _millimetre_binding, _parse, _ring,
                             _shell_topology, _wall)

Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Row = tuple[Number, Number, Number, Number]
EPS = 1e-5


class Occurrence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    file: str = Field(pattern=r"^[^/\\:]+\.[sS][tT][eE]?[pP]$")
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    pose: tuple[Row, Row, Row]

    @model_validator(mode="after")
    def rigid(self):
        x, y, z = (r[:3] for r in self.pose)
        if (any(abs(math.hypot(*v)-1) > 1e-10 for v in (x, y, z))
                or abs(sum(a*b for a, b in zip(x, y))) > 1e-10 or math.dist(_cross(x, y), z) > 1e-10):
            raise ValueError("expected a proper rigid rotation")
        return self


class ThreadDimensions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tap: str
    entry_mm: tuple[Number, Number, Number]
    major_mm: Number = Field(gt=0)
    depth_mm: Number = Field(gt=0)
    basis: str = Field(pattern=r"\S")


class ThreadEnvelope(ThreadDimensions):
    site: int = Field(strict=True, ge=0)


class StandaloneThread(ThreadDimensions):
    """A drawing callout without a mating component in this scene."""
    site: str = Field(pattern=r"\S")
    inward: tuple[Number, Number, Number]
    drill_diameter_mm: Number = Field(gt=0)
    drill_depth_mm: Number = Field(gt=0)

    @model_validator(mode="after")
    def geometry(self):
        if abs(math.hypot(*self.inward) - 1) > 1e-8:
            raise ValueError("expected unit drilling direction")
        if self.major_mm <= self.drill_diameter_mm or self.depth_mm >= self.drill_depth_mm:
            raise ValueError("expected larger thread diameter and a residual straight pilot")
        return self


class PilotTrial(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: SiteID
    tap: str
    entry_mm: tuple[Number, Number, Number]
    new_straight_mm: Number = Field(gt=0, le=1e6)
    min_wall_mm: Number | None = Field(default=None, gt=0)
    basis: str = Field(pattern=r"\S", max_length=1024)


class AccessSection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"\S", max_length=128)
    diameter_mm: Number = Field(gt=1e-4, le=1e6)
    length_mm: Number = Field(gt=1e-4, le=1e6)


class AccessSweep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"\S", max_length=128)
    site: int = Field(strict=True, ge=0)
    plate: str
    entry_mm: tuple[Number, Number, Number]
    stroke_mm: Number = Field(gt=0, le=1e6)
    radial_allowance_mm: Number = Field(ge=0, le=1e6)
    sections: list[AccessSection] = Field(min_length=1, max_length=16)
    basis: str = Field(pattern=r"\S", max_length=1024)


class LateInstallProbe(BaseModel):
    spacer_fit: SpacerFit | None = None
    model_config = ConfigDict(extra="forbid")
    sweep: str = Field(pattern=r"\S", max_length=128)
    part: str = Field(pattern=r"\S", max_length=128)
    head: str = Field(pattern=r"\S", max_length=128)
    start_gap_mm: Number = Field(gt=1e-4, le=1e5)
    basis: str = Field(pattern=r"\S", max_length=1024)


class SideExit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: int = Field(strict=True, ge=0)
    sweep: str = Field(pattern=r"\S", max_length=128)
    head: str = Field(pattern=r"\S", max_length=128)
    shank_mm: Number = Field(gt=EPS, le=1e6)
    lift_mm: Number = Field(gt=EPS, le=1e6)
    side_mm: tuple[Number, Number, Number]
    basis: str = Field(pattern=r"\S", max_length=1024)


class AccessRelief(BaseModel):
    model_config = ConfigDict(extra="forbid")
    part: str
    name: str = Field(pattern=r"\S", max_length=128)
    diameters_mm: list[Annotated[Number, Field(gt=1e-4, le=1e6)]] = Field(min_length=1, max_length=8)
    min_web_mm: Number = Field(gt=EPS, le=1e6)
    extra_radial_mm: Number = Field(gt=EPS, le=1e6)
    basis: str = Field(pattern=r"\S", max_length=1024)


class Scene(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parts: list[Occurrence] = Field(min_length=2)
    moving: str
    withdrawal_mm: tuple[Number, Number, Number]
    sites: list[MountingSite] = Field(min_length=1)
    thread_envelopes: list[ThreadEnvelope] = Field(default_factory=list)
    standalone_threads: list[StandaloneThread] = Field(default_factory=list)
    pilot_trials: list[PilotTrial] = Field(default_factory=list, max_length=128)
    pilot_comparison: PilotComparison | None = None
    pilot_readback: Occurrence | None = None
    late_install_probe: LateInstallProbe | None = None
    access_sweeps: list[AccessSweep] = Field(default_factory=list, max_length=512)
    recheck_after_withdrawal: bool = Field(default=False, strict=True)
    withdrawal_search: WithdrawalSearch | None = None
    access_relief: AccessRelief | None = None
    side_exits: list[SideExit] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def references(self):
        ids = {p.id for p in self.parts}
        if len(ids) != len(self.parts) or self.moving not in ids or not any(self.withdrawal_mm):
            raise ValueError("expected unique instances, one moving instance and nonzero withdrawal")
        seen = set()
        for thread in self.thread_envelopes:
            if thread.site in seen or thread.site >= len(self.sites):
                raise ValueError("duplicate or unknown thread site")
            seen.add(thread.site)
            site = self.sites[thread.site]
            if thread.tap != site.tap or math.dist(thread.entry_mm, site.entry_mm) > EPS:
                raise ValueError("thread reference does not match mounting schedule")
            if thread.major_mm <= site.drill_diameter_mm or thread.depth_mm >= site.drill_depth_mm:
                raise ValueError("expected larger thread diameter and a residual straight pilot")
        for thread in self.standalone_threads:
            if thread.site in seen or thread.tap not in ids:
                raise ValueError("duplicate standalone ID or missing occurrence")
            seen.add(thread.site)
        for site in self.sites:
            if {site.tap, site.plate} - ids or site.tap == site.plate:
                raise ValueError("invalid site instance")
            if site.notch_fit:
                raise ValueError("notch allowances require a separate assembly preflight")
            if site.drill_profile or site.clearance_groove:
                raise ValueError("profiled rim check unsupported")
        probes = set()
        for probe in self.access_sweeps:
            key = probe.site, probe.name.strip()
            if probe.site >= len(self.sites) or key in probes:
                raise ValueError("duplicate or unknown access sweep")
            probes.add(key)
            site = self.sites[probe.site]
            if (probe.plate != site.plate or math.dist(site.entry_mm, probe.entry_mm) > EPS
                    or len({s.name.strip() for s in probe.sections}) != len(probe.sections)):
                raise ValueError("access sweep needs registered plate, entry and distinct section names")
        if late := self.late_install_probe:
            probes = [p for p in self.access_sweeps if p.name == late.sweep]
            if (late.part not in ids or len(self.parts) > 64 or len(self.sites) > 128
                    or len(probes) != len(self.sites) or len(self.thread_envelopes) != len(self.sites)
                    or any(p.sections[0].name != late.head for p in probes)):
                raise ValueError("late installation needs full named head and thread coverage, <=64 parts, <=128 sites")
        named = {(p.site, p.name): p for p in self.access_sweeps}
        for trial in self.side_exits:
            probe = named.get((trial.site, trial.sweep))
            if (not probe or probe.sections[0].name != trial.head or len(probe.sections) < 2
                    or trial.site not in seen or trial.lift_mm >= probe.stroke_mm):
                raise ValueError("side exit needs registered thread, head and a longer driver stroke")
            site = self.sites[trial.site]
            if (site.hole_type != "plain" or not EPS < math.hypot(*trial.side_mm) <= 1e6
                    or abs(sum(a*b for a, b in zip(site.inward, trial.side_mm))) > 1e-8):
                raise ValueError("side exit requires a plain hole and a transverse move")
        if self.recheck_after_withdrawal and not any(
            self.moving not in (self.sites[r.site].plate, self.sites[r.site].tap) for r in self.access_sweeps
        ):
            raise ValueError("withdrawal recheck requires a fixed joint probe")
        if self.withdrawal_search and not any(r.name == self.withdrawal_search.name for r in self.access_sweeps):
            raise ValueError("withdrawal search needs a named access sweep")
        if self.access_relief:
            relief = self.access_relief
            if (not self.sites or relief.part not in ids or len(set(relief.diameters_mm)) != len(relief.diameters_mm)
                    or sum(r.name == relief.name for r in self.access_sweeps) != len(self.sites)):
                raise ValueError("relief requires a known part, distinct diameters and full probe coverage")
        if self.pilot_readback and self.pilot_readback.id not in {c.tap for c in self.pilot_trials}:
            raise ValueError("pilot readback must target an occurrence with pilot trials")
        schedule = _sites(self.sites, self.standalone_threads)
        changed = set()
        for trial in self.pilot_trials:
            site = schedule.get(trial.site)
            if (not site or trial.site in changed or trial.tap != site.tap
                    or math.dist(trial.entry_mm, site.entry_mm) > EPS
                    or trial.new_straight_mm <= site.drill_depth_mm + 2*EPS):
                raise ValueError("pilot trial needs a unique registered site and increased straight depth")
            changed.add(trial.site)
        if self.pilot_comparison:
            if self.pilot_trials:
                raise ValueError("choose either one joint trial or a comparison")
            for req in self.pilot_comparison.requirements:
                site = schedule.get(req.site)
                if (not site or req.site not in seen or site.tap != req.tap
                        or math.dist(req.entry_mm, site.entry_mm) > EPS):
                    raise ValueError("comparison requires registered positions and thread envelopes")
            for option in self.pilot_comparison.options:
                for setting in option.settings:
                    if setting.new_straight_mm <= schedule[setting.site].drill_depth_mm + 2*EPS:
                        raise ValueError("comparison requires increased straight depths")
        return self


def _compare_trials(scene, shapes, sites, walls, hold):
    from .step_pilot_trial import pilot_trials

    study = scene.pilot_comparison
    envelopes = {s.site: s for s in [*scene.thread_envelopes, *scene.standalone_threads]}
    holds = ["baseline_review"] if hold else []
    hashes = {part.id: part.sha256 for part in scene.parts}
    if any(list(hashes.values()).count(hashes[r.tap]) > 1 for r in study.requirements):
        holds.append("shared_source_requires_instance_review")

    excess = {r.site: r.budget.thread_excess_mm for r in study.requirements if r.budget}

    def extended(spec):
        return spec.model_copy(update={"depth_mm": spec.depth_mm+excess.get(spec.site, 0.)})

    def run(depths):
        changes = [PilotTrial(site=r.site, tap=r.tap, entry_mm=r.entry_mm, new_straight_mm=depths[r.site],
                              min_wall_mm=r.min_wall_mm, basis=study.basis) for r in study.requirements]
        trial = scene.model_copy(update=dict(
            pilot_comparison=None, pilot_trials=changes,
            thread_envelopes=[extended(t) for t in scene.thread_envelopes],
            standalone_threads=[extended(t) for t in scene.standalone_threads]))
        return pilot_trials(shapes, trial, sites, walls)

    return compare_pilots(study, envelopes, run, holds, schedule=sites)


def _local_geometry(data):
    rows, solids = _parse(data)
    if len(solids) != 1:
        raise ValueError(f"expected one STEP BREP solid, found {len(solids)}")
    solid, = solids
    if rows[solid][0] != b"MANIFOLD_SOLID_BREP":
        raise ValueError("expected MANIFOLD_SOLID_BREP, got BREP_WITH_VOIDS")
    binding = _millimetre_binding(rows, [(k, refs[-1]) for k, (kind, refs, _) in rows.items()
                                         if kind == b"ADVANCED_BREP_SHAPE_REPRESENTATION" and solid in refs[:-1]])
    shell, = rows[solid][1]
    loops, owners, _ = _shell_topology(rows, shell)
    pilots = {tuple(p["rim_edges"]): p for p in _blind_pilots(rows, loops, owners, binding["context"])}
    rims, walls = [], []
    for face, bounds in loops.items():
        if rows[rows[face][1][-1]][0] != b"PLANE":
            continue
        for edges in bounds:
            ring = _ring(rows, edges)
            if not ring:
                continue
            rims.append(ring)
            key = tuple(sorted(edges))
            wall = _wall(rows, loops, owners, face, edges)
            record = dict(face=face, edges=key, pilot=pilots.get(key))
            if (wall and len(wall[3]) == 1 and _complementary(rows, edges)
                    and all(len(loops[f][0]) == 4 for f in wall[4])):
                sides = set(wall[4])
                far = [e for f in sides for e in loops[f][0] if e not in edges and owners[e] != sides]
                if len(far) == 2 and _ring(rows, far) and _complementary(rows, far):
                    record.update(faces=sorted(sides), opposite=tuple(sorted(far)),
                                  length_mm=math.dist(ring[0], wall[3][0]))
            walls.append(record)
    return rims, walls


def _check_walls(scene, checks, walls, *, through=False):
    """Require each pair of registered rims to bound the same two uninterrupted half-walls."""
    matched = {(r["site"], r["role"]): walls[r["part"]][r["rim_index"]]
               for r in checks if r["matches"] == 1 and not r.get("reused")}
    poses = {p.id: p.pose for p in scene.parts}
    for i, site in _sites(scene.sites, scene.standalone_threads).items():
        pilot = matched.get((i, "drill_entry"), {}).get("pilot")
        row = dict(site=i, part=site.tap, role="drill", expected_mm=site.drill_depth_mm,
                   status="unverified")
        if pilot:
            pose = poses[site.tap]
            direction = [sum(r[j]*pilot["inward"][j] for j in range(3)) for r in pose]
            row.update(faces=pilot["wall_faces"], straight_mm=pilot["straight_depth_mm"],
                       total_mm=pilot["total_depth_mm"], tip_angle_deg=pilot["tip"]["angle_deg"],
                       apex_mm=apply(pose, pilot["tip"]["apex_mm"]))
            if math.dist(direction, site.inward) > EPS:
                row["status"] = "direction_mismatch"
            elif abs(row["straight_mm"] - site.drill_depth_mm) > EPS:
                row["status"] = "depth_mismatch"
            else:
                row["status"] = "matched"
        if not through:
            yield row
        if isinstance(site, StandaloneThread):
            continue

        spans = [("clearance", "clearance_exit", "clearance_entry", site.web_mm)]
        if through:
            spans.insert(0, ("drill", "drill_entry", "drill_exit", site.drill_depth_mm))
        if site.hole_type == "counterbore":
            spans.append(("counterbore", "seat_floor", "seat_entry", site.seat_depth_mm))
        for role, first, last, depth in spans:
            a, b = matched.get((i, first)), matched.get((i, last))
            row = dict(site=i, part=site.tap if role == "drill" else site.plate, role=role,
                       expected_mm=depth, status="unverified")
            if (a and b and a.get("opposite") == b["edges"] and b.get("opposite") == a["edges"]
                    and a["faces"] == b["faces"]):
                row.update(faces=a["faces"], straight_mm=a["length_mm"])
                row["status"] = "matched" if abs(a["length_mm"] - depth) <= EPS else "depth_mismatch"
                if role == "counterbore" and a["face"] != matched.get((i, "clearance_entry"), {}).get("face"):
                    row["status"] = "shoulder_mismatch"
            yield row


def _registered(pose, rims):
    for center, axis, radius in rims:
        direction = tuple(sum(row[i]*axis[i] for i in range(3)) for row in pose)
        yield apply(pose, center), direction, 2*radius


def _expected(site, *, through=False):
    yield site.tap, "drill_entry", 0, site.drill_diameter_mm
    if through:
        yield site.tap, "drill_exit", -site.drill_depth_mm, site.drill_diameter_mm
    if isinstance(site, StandaloneThread):
        return
    yield site.plate, "clearance_exit", 0, site.clearance_diameter_mm
    yield site.plate, "clearance_entry", site.web_mm, site.clearance_diameter_mm
    if site.hole_type == "counterbore":
        yield site.plate, "seat_floor", site.web_mm, site.seat_diameter_mm
        yield site.plate, "seat_entry", site.web_mm + site.seat_depth_mm, site.seat_diameter_mm


def _sites(sites, extra):
    return dict(enumerate(sites)) | {t.site: t for t in extra}


def _unassigned_pilots(rims, walls, checks):
    claimed = {(c["part"], c["rim_index"]) for c in checks
               if c["role"] == "drill_entry" and c["matches"] == 1 and not c.get("reused")}
    for key, records in walls.items():
        for index, record in enumerate(records):
            pilot = record.get("pilot")
            if pilot and (key, index) not in claimed:
                yield dict(part=key, entry_mm=rims[key][index][0], diameter_mm=pilot["pilot_diameter_mm"],
                           straight_mm=pilot["straight_depth_mm"], edges=record["edges"])


def _check_rims(sites, rims, extra=(), *, through=False):
    checks, used = [], {}
    for i, site in _sites(sites, extra).items():
        for key, role, offset, dia in _expected(site, through=through):
            center = [v-offset*n for v, n in zip(site.entry_mm, site.inward)]
            hits = [index for index, (p, axis, diameter) in enumerate(rims[key])
                    if abs(dia-diameter) <= EPS and math.dist(center, p) <= EPS
                    and min(math.dist(axis, site.inward), math.dist(axis, [-v for v in site.inward])) <= EPS]
            row = dict(site=i, part=key, role=role, expected_mm=center, diameter_mm=dia, matches=len(hits))
            if len(hits) == 1:
                row["rim_index"] = hits[0]
                previous = used.setdefault((key, hits[0]), row)
                if previous is not row:
                    previous["reused"] = row["reused"] = True
            checks.append(row)
    return checks


def _apex_distances(shape, point, direction):
    """Apex to trimmed planes and non-coaxial cylinders, not minimum wall thickness."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Lin, gp_Pnt

    apex = gp_Pnt(*point)
    vertex = BRepBuilderAPI_MakeVertex(apex).Vertex()
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    cast = getattr(TopoDS, "Face_s", None) or TopoDS.Face
    closest = dict(plane=None, cylinder=None)
    while explorer.More():
        face = cast(explorer.Current())
        explorer.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Plane:
            kind = "plane"
        elif surface.GetType() == GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            if (math.hypot(*_cross(direction, cylinder.Axis().Direction().Coord())) <= EPS
                    and gp_Lin(cylinder.Axis()).Distance(apex) <= EPS):
                continue
            kind = "cylinder"
        else:
            continue
        distance = BRepExtrema_DistShapeShape(vertex, face)
        if not distance.IsDone() or not distance.NbSolution() or not math.isfinite(distance.Value()):
            return None
        if closest[kind] is None or distance.Value() < closest[kind]["distance_mm"]:
            closest[kind] = dict(distance_mm=distance.Value(), point_mm=distance.PointOnShape2(1).Coord())
    return closest


def _thread_issues(threads):
    for row in threads:
        if row["status"] in ("measured", "measured_with_shoulder"):
            continue
        ref = dict(site=row["site"], part=row["part"])
        if not row.get("surface_distances"):
            yield dict(**ref, reason=row["status"])
            continue
        for segment, record in row["surface_distances"].items():
            if record["segment"] != "inside_sample_no_crossing":
                yield dict(**ref, section=segment, reason=record["segment"],
                           from_mm=record["from_mm"], to_mm=record["to_mm"])


def _enclosing_box(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    # Include native face tolerances. Do not rely on cached display triangles.
    BRepBndLib.Add_s(shape, box, False)
    if box.IsVoid() or box.IsOpen():
        raise ValueError("expected bounded STEP solid")
    low, high = box.CornerMin().Coord(), box.CornerMax().Coord()
    if not all(map(math.isfinite, low + high)):
        raise ValueError("non-finite STEP bounds")
    return low, high


def _near(a, b):
    return all(a[0][i] <= b[1][i]+EPS and b[0][i] <= a[1][i]+EPS for i in range(3))


def _sweep(boxes):
    """Sweep the axis with fewest overlapping intervals. Retain touching boxes."""
    def events(axis):
        return sorted((value, end, i) for i, box in enumerate(boxes)
                      for end, value in enumerate((box[0][axis], box[1][axis]+EPS)))

    def cost(order):
        total = active = 0
        for _, end, _ in order:
            if end:
                active -= 1
            else:
                total += active
                active += 1
        return total

    best = min((events(axis) for axis in range(3)), key=cost)
    active = set()
    for _, end, i in best:
        if end:
            active.remove(i)
            continue
        for j in active:
            if _near(boxes[i], boxes[j]):
                yield (j, i) if j < i else (i, j)
        active.add(i)


def _intersections(shapes, bounds, moving, withdrawal, compact):
    keys = list(bounds)
    boxes = list(bounds.values())
    total = len(keys)*(len(keys)-1)//2
    pairs, tested = [], 0
    indices = _sweep(boxes) if compact else combinations(range(len(keys)), 2)
    for i, j in indices:
        a, b = keys[i], keys[j]
        volume = 0
        if compact or _near(boxes[i], boxes[j]):
            tested += 1
            volume = _common(shapes[a], shapes[b])
        if not compact or volume:
            pairs.append(dict(a=a, b=b, common_mm3=volume))
    if compact:
        index = {key: i for i, key in enumerate(keys)}
        pairs.sort(key=lambda p: (index[p["a"]], index[p["b"]]))

    travel, travel_box, route_tests = _route_intersections(shapes, bounds, moving, withdrawal)
    stats = dict(total=total, disjoint_bounds=total-tested, solid_tests=tested,
                 travel_total=len(travel), travel_solid_tests=route_tests,
                 travel_disjoint_bounds=len(travel)-route_tests, pairs_list="overlaps" if compact else "all")
    return pairs, travel, travel_box, stats


def _route_intersections(shapes, bounds, moving, withdrawal):
    envelope, start, end = _travel_box(shapes[moving], withdrawal)
    route = _enclosing_box(envelope)
    travel, route_tests = {}, 0
    for key in bounds:
        if key != moving:
            nearby = _near(bounds[key], route)
            route_tests += int(nearby)
            travel[key] = _common(shapes[key], envelope) if nearby else 0
    return travel, [start, end], route_tests


class _StepSources:
    """Per-review cache. Evicted shapes can only return from the same verified bytes."""

    def __init__(self):
        self.recent = OrderedDict()
        self.geometry = {}

    def __getitem__(self, key):
        if key not in self.recent:
            path, digest = key
            if path.resolve() != path:
                raise ValueError("STEP path changed after authorization")
            with path.open("rb") as stream:
                data = stream.read(_LIMIT + 1)
            if len(data) > _LIMIT or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"STEP size or hash mismatch for {path.name}")
            if key not in self.geometry:
                self.geometry[key] = _local_geometry(data)
            if len(self.recent) >= 8:
                self.recent.popitem(last=False)
            solid = _read(data)
            if _volume(solid) <= 0:
                raise ValueError("invalid STEP volume")
            self.recent[key] = solid
        self.recent.move_to_end(key)
        return self.recent[key]


class _Placed:
    """Materialize a few exact copies at a time. Keep shared source solids untouched."""
    def __init__(self, loader=None):
        self.loader = loader
        self.sources = {}
        self.recent = OrderedDict()

    def __getitem__(self, key):
        if key not in self.recent:
            if len(self.recent) >= 8:
                self.recent.popitem(last=False)
            source, pose = self.sources[key]
            solid = source if self.loader is None else self.loader[source]
            self.recent[key] = _mounted(solid, pose)
        self.recent.move_to_end(key)
        return self.recent[key]


def check_scene(root, scene, *, allowed_files=None, compact=False):
    import OCP
    from .step_axial_stock import axial_stock
    from .step_wall_distance import thread_checks, wall_distances

    cache = _StepSources()
    shapes, bounds, rims, walls = _Placed(cache), {}, {}, {}
    for part in scene.parts:
        path = (root / part.file).resolve()
        if path.parent != root.resolve():
            raise ValueError("STEP file must be next to the manifest")
        if allowed_files is not None and path not in allowed_files:
            raise ValueError("STEP path changed after authorization")
        key = path, part.sha256
        try:
            bounds[part.id] = _enclosing_box(_mounted(cache[key], part.pose, copy=False))
        except ValueError as exc:
            raise ValueError(f"STEP occurrence {part.id}: {exc}") from exc
        circles, walls[part.id] = cache.geometry[key]
        shapes.sources[part.id] = key, part.pose
        rims[part.id] = list(_registered(part.pose, circles))

    sites = _sites(scene.sites, scene.standalone_threads)
    checks = _check_rims(scene.sites, rims, scene.standalone_threads)
    unassigned = list(_unassigned_pilots(rims, walls, checks))
    wall_checks = list(_check_walls(scene, checks, walls))
    for wall in wall_checks:
        if "apex_mm" in wall:
            wall["apex_distances"] = _apex_distances(shapes[wall["part"]], wall["apex_mm"],
                                                     sites[wall["site"]].inward)
        if wall["role"] == "drill" and wall["status"] == "matched":
            shape, site = shapes[wall["part"]], sites[wall["site"]]
            wall["surface_distances"] = wall_distances(shape, site, wall)
            wall["axial_stock"] = axial_stock(shape, site, wall)
    failed = sorted({c["site"] for c in checks if c["matches"] != 1 or c.get("reused")}
                    | {c["site"] for c in wall_checks if c["status"] != "matched"},
                    key=lambda key: (isinstance(key, str), key))
    pairs, travel, travel_box, screening = _intersections(shapes, bounds, scene.moving, scene.withdrawal_mm, compact)
    unregistered = sorted(set(bounds) - {s.tap for s in scene.sites} - {s.plate for s in scene.sites})
    missing_distances = [w["site"] for w in wall_checks if "apex_mm" in w
                         and not (w["apex_distances"] and w["apex_distances"]["plane"])]
    unresolved = [w["site"] for w in wall_checks if "surface_distances" in w
                  and (not w["surface_distances"] or any(d["segment"] != "inside_sample_no_crossing"
                                                         for d in w["surface_distances"].values()))]
    axial_issues = [w["site"] for w in wall_checks if w["role"] == "drill"
                    and w.get("axial_stock", {}).get("status") != "measured"]
    threads = thread_checks(shapes, scene, wall_checks, extra=scene.standalone_threads)
    omitted = sorted(set(range(len(scene.sites))) - {t.site for t in scene.thread_envelopes})
    thread_issues = list(_thread_issues(threads))
    shoulder_spans = [dict(site=t["site"], part=t["part"], reciprocal_site=t["reciprocal_site"],
                           **t["surface_distances"]["straight"]["shoulder_overlap"])
                      for t in threads if t["status"] == "measured_with_shoulder"]
    trials = []
    if scene.pilot_trials:
        from .step_pilot_trial import pilot_trials

        readback = None
        if part := scene.pilot_readback:
            path = (root / part.file).resolve()
            if path.parent != root.resolve() or (allowed_files is not None and path not in allowed_files):
                raise ValueError("unapproved pilot readback path")
            readback = (part.id, _mounted(cache[path, part.sha256], part.pose, copy=False))
        trials = pilot_trials(shapes, scene, sites, wall_checks, readback=readback)
    access, late_install = [], []
    if scene.access_sweeps:
        from .step_access import check_access, late_install_candidates

        access = check_access(shapes, bounds, sites, scene.access_sweeps, set(failed))
        late_install = late_install_candidates(scene.sites, access)
    withdrawal = None
    if scene.recheck_after_withdrawal:
        from .step_access import withdrawal_access

        withdrawal = withdrawal_access(shapes, bounds, scene, access, set(failed), travel)
    search = None
    if scene.withdrawal_search:
        from .step_access import search_withdrawals

        search = search_withdrawals(shapes, bounds, scene, access, set(failed))
    relief = None
    if scene.access_relief:
        from .step_relief import trial_relief

        relief = trial_relief(scene, shapes, bounds, rims, walls, checks, wall_checks, access, failed, unassigned)
    exits = []
    if scene.side_exits:
        from .step_side_exit import side_exits

        exits = side_exits(scene, shapes, bounds, failed, thread_issues)
    insertion = None
    if scene.late_install_probe:
        from .step_access import late_install_paths

        insertion = late_install_paths(shapes, bounds, scene, late_install)
    hold = bool(exits or relief is not None or (search and search["status"] != "no_obstruction")
                or (withdrawal and (withdrawal["travel_box_contacts"] or withdrawal["endpoint_hits"]
                                or any(g["missing_or_unclear"] for g in withdrawal["groups"])
                                or any(r["status"] != "clear" for r in withdrawal["endpoint_results"])))
                or any(a["status"] != "clear" for a in access)
                or any(t["status"] != "screened" for t in trials)
                or (threads and (omitted or unassigned)) or thread_issues
                or axial_issues or unresolved or missing_distances or failed or unregistered
                or any(p["common_mm3"] for p in pairs) or any(travel.values()))
    comparison = None
    if scene.pilot_comparison:
        comparison = _compare_trials(scene, shapes, sites, wall_checks, hold)
        hold = hold or bool(comparison["holds"])
    if insertion is not None:
        hold = True
    return dict(late_install_paths=insertion, scope="nominal_solids_and_scheduled_bore_walls", production_release=False,
                status="review" if hold else "screened", ocp_version=OCP.__version__,
                thread_issues=thread_issues, shoulder_spans=shoulder_spans,
                unassigned_blind_pilots=unassigned, sites_without_envelope=omitted,
                scene=scene.model_dump(mode="json"), failed_sites=failed, unscheduled_parts=unregistered,
                rim_checks=checks, wall_checks=wall_checks, missing_apex_distances=missing_distances,
                unresolved_surface_sites=unresolved, unresolved_axial_sites=axial_issues, thread_checks=threads,
                pilot_trial_results=trials, pilot_comparison=comparison, access_results=access,
                late_install_candidates=late_install, side_exit_results=exits, withdrawal_access=withdrawal, withdrawal_search=search, access_relief=relief,
                pair_screening=screening, pairs=pairs, travel_box_mm=travel_box, travel_box_common_mm3=travel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    path = parser.parse_args().manifest.resolve()
    try:
        scene = Scene.model_validate_json(path.read_text("utf-8-sig"))
        print(json.dumps(check_scene(path.parent, scene), indent=2, allow_nan=False))
    except (ImportError, ValueError, RuntimeError, IndexError, KeyError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
