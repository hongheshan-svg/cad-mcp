"""From two registered screw eyes to a checked rod STEP and a seat trial."""
from hashlib import sha256
import math

from ..ir.assembly_resolve import invert_rigid
from ..pitch_design import plane_proof, size_rod
from .paired_span import _distance_bound
from .span_resize import _clip, _join, _move
from .arc_slot import _body
from .link_anchor import inspect_anchor
from .pitch_link import EPS, _branch, _threads, _walls, assemble, positions
from .step_edge_balance import _mass as edge_mass
from .step_access import _cylinder
from .step_change import _cut_solids, _difference, _removal_balance
from .step_pair import _bounds, _common, _mounted, _write_step
from .trunnion import screen


def rod_trial(q, rod, delta):
    """Preserve the pin eye and translate the end, with a STEP replay in part coordinates."""
    start, end = q.rod_band_mm
    changed, report = rod, dict(operation="retain", volume_delta_mm3=0.)
    if delta:
        from OCP.gp import gp_Pnt

        if delta < 0:
            raise ValueError("only end extension is supported")
        y, z = q.fixed_yz_mm
        radius = q.male_nominal_mm/2
        axes = {round(x, 8) for (x, h), d, (a, b) in _walls(rod, 1, False)
                if abs(z-h) < EPS and abs(2*radius-d) < EPS and a-EPS <= y-end and b+EPS >= y-start}
        if len(axes) != 1:
            raise ValueError("missing unique round extension band")
        centre = (axes.pop(), 0., z)
        station = y-end+(end-start)/4
        guard = (end-start)/8
        bounds = _bounds(rod)
        a, b = station-guard, station+guard
        band = _clip(rod, 1, a, b, bounds)
        section = _cylinder(centre, (0., 1., 0.), radius, a, b)
        if _cut_solids(band, section) or _cut_solids(section, band):
            raise ValueError("non-solid rod section")
        tip = _clip(rod, 1, bounds[0][1]-1., station, bounds)
        eye = _clip(rod, 1, station, bounds[1][1]+1., bounds)
        fill = _cylinder(centre, (0., 1., 0.), radius, station-delta, station)
        changed = _join(_join(_move(tip, 1, -delta), fill), eye)
        expected = math.pi*radius**2*delta
        proof = _removal_balance(changed, rod, expected)
        origin = gp_Pnt(*(sum(x)/2 for x in zip(*bounds)))
        span = math.dist(*bounds)+delta
        actual = edge_mass(changed, origin, span, [60000])-edge_mass(rod, origin, span, [60000])
        if not math.isclose(actual, expected, rel_tol=1e-8, abs_tol=EPS):
            raise ValueError("edge integral does not reproduce added cylinder")
        report = dict(operation="extend", station_mm=station, checked_interval_mm=[a, b],
                      volume_delta_mm3=actual, expected_delta_mm3=expected, projected=proof)
    pose = q.link_rod.pose
    local = _mounted(changed, invert_rigid(pose)[:3])
    data = _write_step(local)
    saved = _mounted(_body(data, "Z")[0], pose[:3], copy=False)
    if not _difference(changed, saved)["same_solid"]:
        raise ValueError("rod changed during STEP readback")
    before, after = _bounds(rod), _bounds(saved)
    if (math.dist(after[1], before[1]) > EPS
            or math.dist(after[0], (before[0][0], before[0][1]-delta, before[0][2])) > EPS):
        raise ValueError("rod extrema changed after reopening")
    report.update(original_length_mm=before[1][1]-before[0][1], length_mm=after[1][1]-after[0][1],
                  readback=True, sha256=sha256(data).hexdigest())
    return saved, data, report


def _envelopes(q, shapes, diameter):
    x = next(x for (x, z), d, _ in _walls(shapes["sleeve"], 1, True)
             if abs(z-q.moving_yz_mm[1]) < EPS and abs(d-q.sleeve_pilot_mm) < EPS)
    covers = {}
    for k, pin, radius in (("sleeve", q.moving_yz_mm, diameter/2),
                           ("link_rod", q.fixed_yz_mm, q.male_nominal_mm/2),
                           ("swivel", q.moving_yz_mm, None)):
        lo, hi = _bounds(shapes[k])
        if radius is not None:
            cylinder = _cylinder((x, 0., pin[1]), (0., 1., 0.), radius, lo[1]-1, hi[1]+1)
            if _cut_solids(shapes[k], cylinder):
                raise ValueError(k+" exceeds declared cylindrical envelope")
        else:
            radius = max(abs(p[2]-pin[1]) for p in (lo, hi))
        covers[k] = (k != "link_rod", lo[1]-pin[0], hi[1]-pin[0], radius)
    return covers


def _access(q, base, updated, fixed, mount, bolt):
    """Straight insertion corridor before fitting the linkage and after assembly at neutral."""
    _, models = positions(q, base, updated, fixed, mount["shift_mm"], 0.)
    result = []
    for hole in mount["rows"]:
        x, y = hole["anchor_xy_mm"]
        shoulder = hole["shoulder_z_mm"]
        tail = shoulder-bolt.head_height_mm
        for role, diameter, top in (("head", bolt.head_diameter_mm, shoulder),
                                    ("driver", bolt.tool_diameter_mm, tail)):
            corridor = _cylinder((x, y, 0.), (0., 0., 1.), diameter/2, tail-bolt.approach_mm, top)
            box = _bounds(corridor)
            blocked = []
            for name, model in models.items():
                if name in (q.seat, "anchor") or _distance_bound(box, _bounds(model)) > EPS:
                    continue
                volume = _common(model, corridor)
                if volume > 0:
                    blocked.append(dict(member=name, overlap_mm3=volume, fixed=name in fixed))
            result.append(dict(xy_mm=[x, y], path=role, blocked=blocked))
    return dict(paths=result, approach_mm=bolt.approach_mm,
                before_link_clear=not any(b["fixed"] for r in result for b in r["blocked"]),
                at_neutral_clear=not any(r["blocked"] for r in result), installation_verified=False)


def coupon_check(q, source, part, clearance_margin, emit):
    """Compare only a cylindrical patch around each bore, not the complete clevis."""
    import base64
    from .channel_export import _solid
    from .counterbore_plate import export_counterbore_plate
    from .step_pair import _overlap, _read

    report = export_counterbore_plate(part)
    data = base64.b64decode(report.pop("step_base64"))
    coupon = _read(data)
    anchor = _mounted(_body(source, "Z")[0], q.anchor.pose[:3], copy=False)
    lo, hi = _bounds(anchor)
    # Local gauge +Z points down from the upper seating plane.
    frame = [[1., 0., 0., -(lo[0]+hi[0])/2],
             [0., -1., 0., (lo[1]+hi[1])/2],
             [0., 0., -1., hi[2]]]
    master = _mounted(anchor, frame, copy=False)
    if not report["passed"] or len(report["holes"]) != 2:
        raise ValueError("unverified two-hole coupon")
    patches = []
    for hole in report["holes"]:
        x, y = hole["center_mm"]
        radius = hole["counterbore_mm"][0]/2+min(2., clearance_margin/2)
        probe = _cylinder((x, y, 0.), (0., 0., 1.), radius, *hole["span_mm"])
        a, b = (_solid(_overlap(body, probe)[1]) for body in (master, coupon))
        if not _difference(a, b)["same_solid"]:
            raise ValueError("coupon does not reproduce the two mounting shoulders")
        patches.append(dict(xy_mm=[x, y], radius_mm=radius, same_solid=True))
    emit("gauge.step", data)
    return dict(report, patches=patches, world_to_gauge=frame, full_part_equivalence=False)


def design(spec, q, base, raw, parts, extra, emit):
    if spec.travel_deg[0] < base.travel_deg[0] or spec.travel_deg[1] > base.travel_deg[1]:
        raise ValueError("request exceeds registered travel")
    base = base.model_copy(update=dict(travel_deg=spec.travel_deg))
    baseline = screen(base, raw, parts)
    shapes, fixed, measured = assemble(q, base, raw, parts, extra)
    seat = shapes[q.seat]
    stock = _bounds(shapes["anchor"])
    findings = list(baseline["issues"])
    if abs(q.female_nominal_mm-q.male_nominal_mm) > EPS:
        findings.append("thread_nominal_mismatch")
    rows = []
    probes = [v for v in q.probes_deg if spec.travel_deg[0] < v < spec.travel_deg[1]]
    probes.extend(v for v in (spec.travel_deg[0]/2, spec.travel_deg[1]/2) if v not in probes)
    for index, y in enumerate(spec.rows_y_mm, 1):
        mount = inspect_anchor(seat, shapes["anchor"], row_y_mm=y, pilot_mm=q.seat_pilot_mm,
                               clearance_bore_mm=q.anchor_clearance_bore_mm,
                               **spec.bolt.model_dump(exclude={"basis", "approach_mm"}))
        shift = mount["shift_mm"]
        anchor = [a+b for a, b in zip(q.fixed_yz_mm, shift[1:])]
        sizing = size_rod(spec, q, base.pivot_yz_mm, anchor, measured["sleeve_mm"])
        issues = [*findings, *mount["issues"], *sizing["issues"]]
        row = dict(row_y_mm=y, mount=mount, sizing=sizing, issues=issues, anchor_yz_mm=anchor)
        rows.append(row)
        if sizing["issues"]:
            continue
        rod, data, record = rod_trial(q, shapes["link_rod"], sizing["extension_mm"])
        trial = q.model_copy(update=dict(rod_band_mm=sizing["rod_band_mm"], probes_deg=probes))
        updated = dict(shapes, link_rod=rod)
        if _threads(updated, trial) != measured["sleeve_mm"]:
            raise ValueError("reopened rod no longer registers with the nut")
        proof = plane_proof(base.pivot_yz_mm, q.moving_yz_mm, anchor, spec.travel_deg,
                            sizing["revised"]["span_range_mm"][0], _bounds(seat)[0][2],
                            _envelopes(trial, updated, spec.sleeve_envelope_mm), spec.seat_gap_mm)
        if not proof["proven"]:
            issues.append("seat_clearance_unproven")
        branch = _branch(trial, base, updated, fixed, measured, shift)
        issues.extend(branch["issues"])
        access = _access(trial, base, updated, fixed, mount, spec.bolt)
        if not access["before_link_clear"]:
            issues.append("anchor_approach_blocked")
        row.update(rod=record, seat_clearance=proof, motion=branch, access=access)
        if not issues:
            row["file"] = f"row-{index}-trial.step"
            emit(row["file"], data)
    return dict(basis=spec.basis, source_basis=q.basis, thread_basis=q.thread_basis,
                bolt_basis=spec.bolt.basis, travel_deg=spec.travel_deg, base_issues=findings,
                base_clearance_deg=baseline["clearance_prefix_deg"], original_mount=measured["mount"],
                anchor_bounds_mm=stock, rows=rows, thread_verified=False, strength_verified=False,
                continuous_assembly_clearance_verified=False, motion_authorized=False,
                production_release=False, purchase_authorized=False, assembly_release=False)
