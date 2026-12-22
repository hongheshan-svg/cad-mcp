"""Drill a trial copy only after checking the original obstruction and protected material."""
import base64
import hashlib
import math
from itertools import combinations

from ..access_revision import screen_diameters
from ..selection_order import screening_only
from .access_patterns import access_sites, access_stock
from .arc_handling import _member
from .arc_slot import _body
from .channel_export import _solid
from .pivot_joint import design_pivot_joint
from .step_access import _cylinder
from .step_change import _bores, _cut_shape, _cut_solids, _difference
from .step_pair import _bounds, _common, _mounted
from .translation import _gap


def _column(xy, diameter, lo, hi):
    return _cylinder((*xy, 0.), (0., 0., 1.), diameter/2, lo, hi)


def _tool_access(q, sites, seating, margin, load, plate):
    """Outer tool stages start at the shoulder. Check after-installation covers independently."""
    a = q.joint.installation
    top = _bounds(_mounted(plate, a.plate.pose[:3]))[1][2]
    covers, envelopes = {}, {}
    for name, item in q.covers.items():
        import io
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.STEPControl import STEPControl_Reader
        from .slot_bridge import _box

        reader = STEPControl_Reader()
        if reader.ReadStream("cover.step", io.BytesIO(load(item.part))) != IFSelect_RetDone or not reader.TransferRoots():
            raise ValueError("unreadable access cover")
        shape = reader.OneShape()
        solid, shells = _body(shape, "Z")
        placed = _mounted(solid, item.pose[:3])
        if shells:
            lo, hi = _bounds(_mounted(shape, item.pose[:3]))
            placed = _box(lo[0], hi[0], lo[1], hi[1], lo[2], hi[2])
        envelopes[name] = dict(loose_shells=shells, full_box=bool(shells), sha256=item.part.sha256)
        if _bounds(placed)[0][2] < top-1e-5:
            raise ValueError("expected a single overhead cover above the plate")
        covers[name] = placed
    for left, right in combinations(covers.values(), 2):
        if _common(left, right) or _common(right, left):
            raise ValueError("overlapping access covers")
    high = max([top]+[_bounds(s)[1][2] for s in covers.values()])
    service = q.driver_mm if q.service == "drive" else max(q.head_mm, q.driver_mm)
    issues = []
    for key, site in sites.items():
        original = seating["base_tools"][key]
        shoulder = q.joint.span_mm[1]-original["depth_mm"]
        transition = shoulder+q.reach_mm
        site["reach_above_plate_mm"] = transition-top
        if transition-top <= margin:
            issues.append("short_reach:"+key)
        if (original["counterbore_mm"]-service)/2-q.axis_error_mm < q.joint.min_radial_clearance_mm:
            issues.append("base_counterbore:"+key)
        # A fixed stepped envelope, with the larger shank passing every
        # overhead obstruction down to the final transition plane.
        stop = max(high, transition)+margin+1.
        site["covers"] = {}
        for name, shape in covers.items():
            guard = margin+_member(name, shape)[1]["tolerance_mm"]+q.axis_error_mm
            gaps = [_gap(shape, _column(site["mounted_mm"], d, lo, stop))
                    for d, lo in ((service, shoulder), (q.barrel_mm, transition))]
            site["covers"][name] = dict(tip_mm=gaps[0], barrel_mm=gaps[1], required_mm=guard, **envelopes[name])
            if min(gaps) <= guard:
                issues.append(f"cover:{key}/{name}")
    return issues


def _faces(plate):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from .locator_walls import _items

    # Bounding boxes include kernel tolerances. Cut and integrate between
    # the measured planar surfaces, never the padded extrema.
    zs = []
    for face in _items(plate, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Plane and abs(surface.Plane().Axis().Direction().Z()) > 1-1e-12:
            zs.append(surface.Plane().Location().Z())
    if not zs or min(zs) >= max(zs) or math.dist((min(zs), max(zs)), [p[2] for p in _bounds(plate)]) > 1e-5:
        raise ValueError("expected planar Z faces on the access plate")
    return min(zs), max(zs)


def _full_stock(q, plate, sites, diameter, guard):
    """Require a continuous annular web, including near pockets and non-circular boundaries."""
    lo, hi = _faces(plate)
    extent = diameter+q.diameter_pm_mm+2*(q.axis_error_mm+q.min_web_mm+guard)
    volume = math.pi*(extent/2)**2*(hi-lo)
    blocked = []
    for key, site in sites.items():
        region = _column(site["local_mm"], extent, lo, hi)
        if (_cut_solids(region, plate)
                or not math.isclose(_common(region, plate), volume, rel_tol=1e-8, abs_tol=1e-5)):
            blocked.append("incomplete_stock:"+key)
    return blocked


def _revise(data, plate, sites, diameter):
    from .access_step import write_access_step

    lo, hi = _faces(plate)
    centers = [s["local_mm"] for s in sites.values()]
    expected = math.pi*(diameter/2)**2*(hi-lo)
    history, result = [], plate
    for key, point in zip(sites, centers, strict=True):
        drill = _column(point, diameter, lo-1, hi+1)
        chip = _common(result, drill)
        if not math.isclose(chip, expected, rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError("unexpected material in access hole "+key)
        result = _solid(_cut_shape(result, drill))
        history.append(dict(site=key, center_mm=point, removed_mm3=chip))
    output = write_access_step(data, plate, result, centers, diameter)
    reopened, shells = _body(output, "Z")
    if shells or not _difference(result, reopened)["same_solid"]:
        raise ValueError("reopened revision differs from the trial")
    delta = _difference(plate, reopened, replayed_cut=True)
    bores = _bores(plate, reopened)
    if (delta["added"]["count"] or delta["removed"]["count"] != len(sites)
            or not math.isclose(delta["removed"]["volume_mm3"], expected*len(sites), rel_tol=1e-8, abs_tol=1e-5)
            or bores["before_only"]["count"] or bores["after_only"]["count"] != len(sites)):
        raise ValueError("unintended access revision")
    return output, dict(operations=history, difference=delta, bores=bores, diameter_mm=diameter,
                        sha256=hashlib.sha256(output).hexdigest(), readback=True)


@screening_only
def design_access_revision(q, load):
    joint = q.joint.model_copy(deep=True)
    a = joint.installation
    include_step, a.include_step = a.include_step, False
    original, _ = design_pivot_joint(joint, load)
    source = a.plate.part
    report = dict(status="hold", basis=q.basis, source_sha256=source.sha256, service=q.service,
                  head_removal_verified=False, motion_authorized=False, strength_verified=False,
                  rework_authorized=False, assembly_release=False, issues=[],
                  pending=["fastener_and_socket", "material_and_stress", "chip_control", "retention",
                           "welds_and_support", "unlisted_components", "manufacturing_and_cost"])
    if "installation" not in original:
        return dict(report, issues=["pivot_sizing"], sizing=original)
    initial = original["installation"]
    report.update(before=initial, trial_key=original["trial_key"])
    if initial["geometric_routes"]:
        return dict(report, issues=["no_blocked_requirement"])
    data = load(source)
    plate, inventory = access_stock(data, q.protections)
    guard = initial["tolerance_guard_mm"]
    margin = a.clearance_mm+guard
    sites = access_sites(q, inventory["walls"], guard)
    report.update(sites=sites, protection=inventory)
    for name in sites:
        obs = initial["base_tools"][name]
        if not obs["clear_before"] or set(obs["blocked_by"]) != {"Plate"}:
            report["issues"].append("not_an_isolated_plate_blockage:"+name)
    report["issues"].extend(_tool_access(q, sites, initial, margin, load, plate))
    options = screen_diameters(q, sites, margin)
    report["diameters"] = options
    if report["issues"]:
        return report

    choice = None
    for option in options:
        option["stock_checked"] = False
        if option["issues"] or choice is not None:
            continue
        option["stock_checked"] = True
        option["issues"].extend(_full_stock(q, plate, sites, option["diameter_mm"], guard))
        if not option["issues"]:
            choice = option
    if choice is None:
        return dict(report, issues=["no_safe_geometric_window"])
    d = choice["diameter_mm"]

    # A smaller concentric hole preserves at least as much stock and land as
    # every larger candidate. Re-run the assembly with the selected STEP.
    output, change = _revise(data, plate, sites, d)
    revised = source.model_copy(update={"sha256": change["sha256"]})
    a.plate.part = revised
    a.include_step = include_step
    service = q.driver_mm if q.service == "drive" else max(q.driver_mm, q.head_mm)
    for key in sites:
        a.base_tools[key].diameter_mm = service+2*q.axis_error_mm+q.diameter_pm_mm

    def reload(ref):
        if ref is revised:
            return output
        return load(ref)

    rerun, _ = design_pivot_joint(joint, reload)
    report.update(change=change, after=rerun["installation"])
    report["comparison"] = dict(
        original_envelope_exceeds_new_hole=[
            k for k in sites if initial["base_tools"][k]["tool_diameter_mm"] > d-q.diameter_pm_mm],
        checked_envelope_mm=service, diameter_mm=d,
        support_loss_mm2=(initial["seating"]["plate_support"]["area_mm2"]
                          - report["after"]["seating"]["plate_support"]["area_mm2"]),
        head_gap_lower_mm=choice["head_gap_lower_mm"], remaining_web_lower_mm=choice["wall_web_lower_mm"],
        tool_gap_lower_mm=choice["gap_lower_mm"], scope="access_at_registered_pose_only")
    if not report["after"]["geometric_routes"]:
        return dict(report, issues=["revised_installation_withheld"])
    report["plate"] = dict(sha256=change["sha256"], step_base64=base64.b64encode(output).decode("ascii"),
                           frame="source_local", readback=True)
    if include_step:
        report["installed"] = rerun["trial"]["installed"]
    return report
