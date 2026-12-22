"""Re-evaluate a family of socket screws against one measured, registered three-part joint."""
import base64
import hashlib

from ..backed_fastening import compare, fit_at_site, tool_request
from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import matmul, translate
from ..slot_layout import _d
from ..socket_access import plan_socket_access
from ..socket_sweep import swept_profile
from .backed_joint import measure_stack
from .bench_export import _roundtrip
from .socket_cap import measure_socket_cap
from .stack_access import _hit
from .step_change import _difference
from .step_pair import _common, _mounted, _read
from .step_scene import _enclosing_box, _near


def _geometry(candidate, screw):
    m = measure_socket_cap(screw)
    end = candidate.external
    if (abs(m["length_mm"]-candidate.length_mm) > 1e-6 or
            abs(m["shank_mm"]-end.diameter_mm) > 1e-6):
        raise ValueError("screw STEP differs from registered nominal length or diameter")
    if end.full_form_mm and (end.full_form_mm[0] < m["tip_chamfer_mm"]
                             or _d(end.full_form_mm[1]) > _d(candidate.length_mm)-_d(candidate.length_error_mm)):
        raise ValueError("complete external thread cannot include tip chamfer or extend past minimum length")
    return m


def _access(q, request, driver, row, others):
    """Check the entire declared outward stroke, including withdrawal after following the screw."""
    from .step_access import _cylinder

    height = row["head_height_mm"]
    radial = _d(q.radial_loss_mm)+_d(q.tools.centering_mm)
    profile = swept_profile(request, driver, head_height_mm=height, face_error_mm=q.face_error_mm, offset_mm=radial)
    origin = (*row["axis_mm"], row["seat_z_mm"])
    step = 0.
    bands, hits = [], []
    axial = q.face_error_mm+q.tools.passage_gap_mm
    for end, diameter in profile:
        a, b = step-axial, float(end)+axial
        probe = _cylinder(origin, (0, 0, -1), float(diameter)/2, a, b)
        box = _enclosing_box(probe)
        for key, (solid, bounds) in others.items():
            if _near(box, bounds):
                hit = _hit(probe, solid, origin[2], -1)
                if hit["status"] != "separated":
                    hits.append(dict(neighbor=key, band=len(bands), **hit))
        bands.append(dict(start_mm=a, end_mm=b, diameter_mm=float(diameter)))
        step = float(end)
    return dict(bands=bands, hits=hits, clear=bool(bands) and not hits)


def _export(objects, code, site):
    from .joint_section import axial_section

    restored, data = _roundtrip(objects)
    for key, obj in objects.items():
        if not _difference(obj, restored[key])["same_solid"]:
            raise ValueError(f"trial member changed during STEP readback: {key}")
    return dict(code=code, members=list(objects), sha256=hashlib.sha256(data).hexdigest(),
                section=axial_section(restored, site),
                step_base64=base64.b64encode(data).decode("ascii"), same_solids=True,
                scope="three_members_and_screws_only", threaded_overlap_mode="major_diameter_in_pilot",
                native_verified=False, production_release=False)


def _trial(q, option, sites, members, neighbors, load):
    screw = _read(load(option.source))
    measured = _geometry(option, screw)
    code = option.external.part_no
    frame = [*measured["frame"], [0., 0., 0., 1.]]
    tools = q.tools
    socket_ok = (tools.socket_flats_min_mm <= measured["socket_flats_mm"]
                 and tools.straight_start_mm >= measured["straight_start_mm"]
                 and tools.straight_end_mm <= measured["straight_end_mm"])
    poses = [matmul(translate(*s["axis_mm"], s["seat_z_mm"]), frame) for s in sites]
    placed = {f"screw{i+1}": _mounted(screw, pose[:3]) for i, pose in enumerate(poses)}
    objects = {**neighbors, **{k: (v, _enclosing_box(v)) for k, v in placed.items()}}
    common = {t.code for t in tools.drivers}
    checks, issues, pending = [], set(), set()
    if not socket_ok:
        issues.add("socket_limits")
    for site, (name, bolt), pose in zip(sites, placed.items(), poses, strict=True):
        check = fit_at_site(q, option, measured, site)
        # The declared threads are not geometrically formed. Report the pilot
        # overlap separately and never discard interference with either other plate.
        hits = {k: _common(bolt, v) for k, v in members.items()}
        if hits["backing"] > 0:
            check["issues"].append("backing_collision")
        if hits["clamped"] > 0:
            check["issues"].append("clamped_collision")
        others = {k: obj for k, obj in objects.items() if k != name}
        static = {}
        for k, (solid, bounds) in others.items():
            if _near(objects[name][1], bounds):
                hit = _hit(bolt, solid, site["seat_z_mm"], -1)
                if hit["status"] != "separated":
                    static[k] = hit
        if static:
            check["issues"].append("installed_collision")
        check.update(pose=pose, nominal_overlap_mm3=hits, installed_hits=static, drivers=[])
        if socket_ok and not check["issues"]:
            request = tool_request(q, option, measured, site)
            result = plan_socket_access(request)
            for tool, row in zip(tools.drivers, result["candidates"], strict=True):
                if row["installed"]["feasible"]:
                    sweep = _access(q, request, tool, dict(site, head_height_mm=measured["head_height_mm"]), others)
                    row["sweep"] = sweep
                    if not sweep["clear"]:
                        common.discard(tool.code)
                else:
                    common.discard(tool.code)
                check["drivers"].append(row)
        else:
            common.clear()
        issues.update(check["issues"])
        pending.update(check["pending"])
        checks.append(check)
    if not common and not issues:
        issues.add("no_common_driver")
    if option.safety == "fail":
        issues.add("safety_review_failed")
    return (dict(code=code, source_sha256=option.source.sha256, measured=measured, sites=checks,
                 common_drivers=sorted(common), issues=sorted(issues), pending=sorted(pending),
                 safety=option.safety, basis=option.basis, total_cost_minor=option.total_cost_minor),
            placed)


def _stack(q, load):
    def place(ref):
        return _mounted(_read(load(ref.part)), ref.pose[:3])

    members = {k: place(getattr(q, k)) for k in ("clamped", "tapped", "backing")}
    sites = measure_stack(**members, axes=q.axes_mm, pilot_mm=q.pilot_mm, nominal_mm=q.internal.diameter_mm)
    neighbors = {}
    for name, ref in q.neighbors.items():
        solid = place(ref)
        neighbors["neighbor:"+name] = solid, _enclosing_box(solid)
    return members, sites, neighbors


def plan_backed_joint(q, load):
    members, sites, neighbors = _stack(q, load)
    rows, trial = [], None
    for option in q.options:
        row, placed = _trial(q, option, sites, members, neighbors, load)
        rows.append(row)
        if q.export_code == row["code"] and not row["issues"] and not row["pending"]:
            trial = _export({**members, **placed}, row["code"], sites[0])
    return dict(status="hold", evidence=q.evidence, unresolved=q.unresolved, basis=q.basis,
                input_sha256=spec_digest(q.model_dump(mode="json")), sites=sites, candidates=rows,
                registered_neighbors=sorted(q.neighbors), selection_review=compare(q, rows), currency=q.currency,
                export=trial, scope="specified_axes_and_strokes_only", thread_verified=False, native_verified=False,
                strength_verified=False, assembly_authorized=False, production_release=False, purchase_authorized=False)
