"""Register blind tapped joints against a saved assembly and size a coaxial driver."""
import math
from types import SimpleNamespace
from typing import Literal

from pydantic import Field, model_validator

from .counterbore_joint import CounterboreJoint, ScrewScreen, plan_counterbore_joint, rank_screws
from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir.assembly import MountingSite
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .learn.layout_neighbors import PairChecks, body_inventory
from .learn.occurrences import installed_occurrences
from .learn.step_pair import _common
from .slot_layout import Allowance, Length


class DriverStudy(Strict):
    basis: Label
    shaft_diameter_mm: Length
    handle_diameter_mm: Length
    handle_length_mm: Length
    reaches_mm: list[Length] = Field(min_length=1, max_length=12, description="从头顶至粗柄前端的备选距离")
    radial_allowance_mm: Allowance
    exit_reserve_mm: Length


class InstalledJointFiles(Strict):
    structure: Label
    structure_sha256: Digest
    configuration: Label
    assembly_sha256: Digest
    seat_path: Label
    tap_path: Label
    seat: RouteExport
    tap: RouteExport
    tap_source: Literal["native_export", "archive_trial"]
    neighbors: list[RouteExport] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_components(self):
        if self.seat_path == self.tap_path or self.seat.native_sha256 == self.tap.native_sha256:
            raise ValueError("use distinct seated and tapped components")
        return self


class InstalledBlindJoint(InstalledJointFiles):
    clearance_diameter_mm: Length
    drill_diameter_mm: Length
    thread_depth_mm: Length
    expected_count: int = Field(strict=True, ge=1, le=32)
    screws: ScrewScreen


class BlindFastening(InstalledBlindJoint):
    driver: DriverStudy

    @model_validator(mode="after")
    def validate_study(self):
        if len(set(self.driver.reaches_mm)) != len(self.driver.reaches_mm):
            raise ValueError("duplicate driver reach")
        if self.driver.handle_diameter_mm < self.driver.shaft_diameter_mm:
            raise ValueError("handle must cover the smaller shaft")
        if self.expected_count*len(self.screws.options)*len(self.driver.reaches_mm) > 512:
            raise ValueError("split large driver studies")
        return self


def _match_sites(q, sources, frames):
    from .learn.step_counterbores import counterbores_from_bytes
    from .learn.step_scene import EPS, _check_rims, _check_walls, _local_geometry, _registered

    measured = counterbores_from_bytes(sources["Seat"])
    group = [s for s in measured["sites"] if abs(s["bore_diameter_mm"]-q.clearance_diameter_mm) <= EPS]
    if measured["unresolved"] or len(group) != q.expected_count:
        raise ValueError("counterbore count or topology differs from expected group")
    rims, walls = {}, {}
    for key, data in sources.items():
        circles, walls[key] = _local_geometry(data)
        rims[key] = list(_registered(frames[key][:3], circles))
    sites, matches = [], []
    for h in group:
        if h["issues"] or h["termination"] != "outer_plane":
            raise ValueError("require an uninterrupted counterbore with an outer exit")
        start, end, floor = (apply(frames["Seat"], h[k+"_mm"]) for k in ("entry", "exit", "shoulder"))
        normal = [(b-a)/math.dist(start, end) for a, b in zip(start, end)]
        hits = []
        for w in walls["Tap"]:
            pilot = w.get("pilot")
            if not pilot or abs(pilot["pilot_diameter_mm"]-q.drill_diameter_mm) > EPS:
                continue
            direction = [sum(a*b for a, b in zip(row[:3], pilot["inward"])) for row in frames["Tap"][:3]]
            point = apply(frames["Tap"], pilot["rim_center_mm"])
            if math.dist(end, point) <= EPS and math.dist(normal, direction) <= EPS:
                hits.append(pilot)
        if len(hits) != 1:
            raise ValueError("expected one coaxial blind pilot behind every selected shoulder")
        pilot, = hits
        sites.append(MountingSite(plate="Seat", tap="Tap", entry_mm=end, inward=normal,
                                  web_mm=round(math.dist(end, floor), 6),
                                  seat_depth_mm=round(h["seat_depth_mm"], 6),
                                  seat_diameter_mm=round(h["seat_diameter_mm"], 6),
                                  drill_diameter_mm=round(pilot["pilot_diameter_mm"], 6),
                                  clearance_diameter_mm=round(h["bore_diameter_mm"], 6),
                                  drill_depth_mm=round(pilot["straight_depth_mm"], 6)))
        matches.append(dict(shoulder_face=h["shoulder_face"], pilot_face=pilot["plane_face"],
                            shoulder_mm=floor, outer_mm=start))
    checks = _check_rims(sites, rims)
    scene = SimpleNamespace(sites=sites, standalone_threads=[],
                            parts=[SimpleNamespace(id=k, pose=v[:3]) for k, v in frames.items()])
    wall_checks = list(_check_walls(scene, checks, walls))
    if (any(r["matches"] != 1 or r.get("reused") for r in checks)
            or any(r["status"] != "matched" for r in wall_checks)):
        raise ValueError("cannot bind unique rims, cylindrical walls and blind tips")
    if any(math.dist(site.inward, sites[0].inward) > EPS for site in sites):
        raise ValueError("split nonparallel fastening groups")
    return sites, dict(matches=matches, rims=checks, walls=wall_checks)


def _placed(q, scene, load):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    if len(scene[2]) > 512:
        raise ValueError("limit fastening assemblies to 512 bodies")
    paths = {q.seat_path: "Seat", q.tap_path: "Tap"}
    refs = [q.seat, q.tap, *q.neighbors]
    for path, ref in zip(paths, refs):
        if scene[0].get(path) != (ref.native_sha256, ref.configuration, 1):
            raise ValueError("select the registered single-solid definitions and configurations")
    sources = {k: load(ref) for k, ref in zip(paths.values(), refs)}
    data = {ref.sha256: sources[k] for k, ref in zip(paths.values(), refs)}
    remaining = 128 << 20

    def read(ref):
        nonlocal remaining
        payload = data[ref.sha256] if ref in (q.seat, q.tap) else load(ref)
        remaining -= len(payload)
        if remaining < 0:
            raise ValueError("limit fastening STEP input to 128 MiB across definitions")
        return payload

    checks = PairChecks(refs, read)
    shapes, inventory = {}, {}
    for path, (digest, config, count) in sorted(scene[0].items()):
        export = checks.refs.get((digest, config))
        placed = checks.placed(scene, path) if export else None
        for i in range(count):
            key = paths.get(path, f"member{len(inventory)}")
            if placed:
                shapes[key] = placed[i]
            else:
                box = scene[3][path][i]
                shapes[key] = BRepPrimAPI_MakeBox(gp_Pnt(*box[:3]), gp_Pnt(*box[3:])).Shape()
            inventory[key] = dict(path=path, configuration=config, native_sha256=digest,
                                  step_sha256=export.sha256 if export else None, proxy=not export,
                                  step_body_id=i+1 if export else None, snapshot_index=None if export else i)
    if not checks.all_used():
        raise ValueError("unused neighboring component export")
    if _common(shapes["Seat"], shapes["Tap"]):
        raise ValueError("the seated components already overlap")
    sites, evidence = _match_sites(q, sources, {key: scene[1][path] for path, key in paths.items()})
    return shapes, inventory, sites, evidence


def _screw_contexts(joint, option, shapes, inventory):
    from .learn.step_access import _cylinder
    from .learn.step_scene import _enclosing_box, _near
    from .learn.translation import _distance

    sites = joint.sites
    length = option.length_mm + option.length_error_mm
    heads, rods = {}, {}
    for i, site in enumerate(sites):
        out = tuple(-n for n in site.inward)
        point = tuple(x+site.web_mm*n for x, n in zip(site.entry_mm, out))
        heads[f"head{i}"] = _cylinder(point, out, joint.head_diameter_mm/2+joint.radial_allowance_mm,
                                       0., joint.head_height_mm)
        rods[f"rod{i}"] = _cylinder(point, out, joint.major_mm/2+joint.radial_allowance_mm, -length, 0.)
    # The head sweep contains the rod after it crosses the shoulder.
    # Behind the shoulder the two registered holes are checked by the stack rules.
    for i, site in enumerate(sites):
        scene = dict(shapes)
        for j in range(len(sites)):
            if i != j:
                scene[f"head{j}"] = heads[f"head{j}"]
                scene[f"rod{j}"] = rods[f"rod{j}"]
        bounds = {k: _enclosing_box(v) for k, v in scene.items()}
        rod = rods[f"rod{i}"]
        box = _enclosing_box(rod)
        conflicts = []
        penetration = False
        for key, other in scene.items():
            if key not in (site.plate, site.tap) and _near(box, bounds[key]):
                gap, overlap = _distance(rod, other, (0., 0., 0.))
                if gap <= 1e-5:
                    conflicts.append(key)
                    if overlap > 0 and not inventory.get(key, {}).get("proxy"):
                        penetration = True
        yield i, site, scene, bounds, conflicts, penetration


def _screen_driver(joint, option, driver, shapes, inventory):
    from .learn.step_access import check_access
    from .learn.step_scene import AccessSweep

    sites = joint.sites
    radial = max(driver.radial_allowance_mm, joint.radial_allowance_mm)
    stroke = option.length_mm + option.length_error_mm + sites[0].seat_depth_mm + driver.exit_reserve_mm
    trials = []
    for i, site, scene, bounds, conflicts, penetration in _screw_contexts(joint, option, shapes, inventory):
        requests = [AccessSweep(
            site=i, name=f"reach{n}", plate="Seat", entry_mm=site.entry_mm, basis=driver.basis,
            stroke_mm=stroke, radial_allowance_mm=radial,
            sections=[dict(name=name, length_mm=h, diameter_mm=d) for name, h, d in (
                ("head", joint.head_height_mm, joint.head_diameter_mm),
                ("shaft", reach, driver.shaft_diameter_mm),
                ("handle", driver.handle_length_mm, driver.handle_diameter_mm))])
            for n, reach in enumerate(driver.reaches_mm)]
        rows = check_access(scene, bounds, sites, requests, set())
        for reach, row in zip(driver.reaches_mm, rows, strict=True):
            hits = [hit for band in row["sections"] for hit in band["hits"]]
            blocked = penetration or any(hit["status"] == "blocked"
                                         and not inventory.get(hit["part"], {}).get("proxy") for hit in hits)
            row.update(reach_mm=reach, shank_contacts=conflicts,
                       proxy_contacts=sorted({k for k in conflicts+[h["part"] for h in hits]
                                              if inventory.get(k, {}).get("proxy")}),
                       status="blocked" if blocked else "review" if hits or conflicts else "clear")
        trials.append(rows)
    common = sorted(reach for i, reach in enumerate(driver.reaches_mm)
                    if all(rows[i]["status"] == "clear" for rows in trials))
    return dict(stroke_mm=stroke, sites=trials, common_reaches_mm=common,
                shortest_tested_mm=common[0] if common else None)


def plan_blind_fastening(request, snapshot, load):
    q = BlindFastening.model_validate(request)
    return _review_joint(q, snapshot, load, _screen_driver, "common_reaches_mm",
                         "static_capture_straight_driver_and_screw_removal")


def _review_joint(q, snapshot, load, screen, common_field, scope, *, export=None):
    root, occurrences = installed_occurrences(q, snapshot)
    if snapshot.get("file", root) != root:
        raise ValueError("assembly root mismatch")
    scene = body_inventory(snapshot, occurrences, {k: k for k in occurrences})
    shapes, inventory, sites, evidence = _placed(q, scene, load)
    joint = CounterboreJoint(**q.screws.model_dump(), tap_type="blind", sites=sites,
                             thread_depth_mm=q.thread_depth_mm)
    initial = plan_counterbore_joint(joint)
    rows = initial["options"]
    trials = {}
    for option, row in zip(joint.options, rows, strict=True):
        if row["failures"]:
            continue
        trial = screen(joint, option, q.driver, shapes, inventory)
        trials[option.code] = trial
        if not trial[common_field]:
            row["failures"].append("no_common_driver")
    result = rank_screws(joint, rows)
    pending = ["preload_and_locking", "actual_driver_and_grip", "fastener_dimensions_and_fillet",
               "thread_identity_and_grade", "assembly_order_and_clearance"]
    if q.tap_source == "archive_trial":
        pending.append("archive_to_native_equivalence")
    if any(r["proxy"] for r in inventory.values()):
        pending.append("unexported_neighbors")
    report = dict(status="hold", scope=scope,
                assembly_sha256=q.assembly_sha256, structure_sha256=q.structure_sha256,
                configuration=q.configuration, tap_source=q.tap_source, inventory=inventory,
                joint=joint.model_dump(mode="json"), registration=evidence, stack_selected=initial["selected"],
                screening=result, driver=q.driver.model_dump(mode="json"), driver_trials=trials,
                pending=pending, production_release=False, purchase_authorized=False, motion_authorized=False)
    if export:
        report["step_trial"] = export(q, joint, report, shapes)
    return report
