"""Reopen the proposed clevis in the registered mechanism and test pin corridors."""
import math

from ..clevis_design import fit_screen, size_blank
from ..ir.assembly_resolve import invert_rigid, matmul
from .arc_slot import _body
from .clevis_body import export_clevis, verify_clevis
from .paired_span import _distance_bound
from .pitch_design import design
from .pitch_link import EPS, assemble, positions
from .step_access import _cylinder
from .step_change import _cut_solids, _difference
from .step_pair import _bounds, _mounted, _overlap


def _cross_feed(models, bounds, yz, span, radius, margin):
    """Enclose every position along a transverse approach from outside the registered scene."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    y, z = yz
    cover = radius+margin
    limits = (min(b[0][1] for b in bounds.values()), max(b[1][1] for b in bounds.values()))
    paths = []
    for sign, limit in zip((-1, 1), limits):
        origin = limit+sign*(cover+1.)
        low, high = sorted((origin, y))
        box = ([span[0]-margin, low-cover, z-cover], [span[1]+margin, high+cover, z+cover])
        probe = BRepPrimAPI_MakeBox(*(gp_Pnt(*point) for point in box)).Shape()
        conflicts = []
        for key, extent in bounds.items():
            if _distance_bound(box, extent) > EPS:
                continue
            volume, _ = _overlap(probe, models[key])
            if volume > 0:
                conflicts.append(key)
        paths.append(dict(from_side_y=sign, start_y_mm=origin, envelope_mm=box,
                          envelope_obstacles=sorted(conflicts), envelope_clear=not conflicts))
    return paths


def insertion(models, yz, outer, diameter, extra, *, margin=.5):
    """Screen lateral prepositioning separately from the coaxial pin and driver strokes."""
    if not math.isfinite(margin) or margin <= 0:
        raise ValueError("positive feed margin required")
    bounds = {k: _bounds(v) for k, v in models.items() if k != "axle"}
    lo, hi = _bounds(models["axle"])
    start, end = lo[0], hi[0]
    centre = sum(p[0] for p in _bounds(models["anchor"]))/2
    if start > centre-outer or end < centre+outer:
        raise ValueError("pin does not span both ears")
    axis = (1., 0., 0.)
    origin = (0., *yz)
    if _cut_solids(models["axle"], _cylinder(origin, axis, diameter/2, start-1, end+1)):
        raise ValueError("pin exceeds cylindrical insertion envelope")

    def blocked(a, b):
        tool = _cylinder(origin, axis, diameter/2, a, b)
        box = _bounds(tool)
        hits = []
        for key, shape in models.items():
            if key == "axle" or _distance_bound(box, bounds[key]) > EPS:
                continue
            volume, overlap = _overlap(tool, shape)
            if volume > 0:
                hits.append(dict(member=key, overlap_mm3=volume, x_mm=[p[0] for p in _bounds(overlap)]))
        return hits

    paths = []
    for sign in (-1, 1):
        stop = centre+sign*(outer+end-start)
        span = [min(start, stop), max(end, stop)]
        extension = sorted((stop, stop+sign*extra))
        hits = blocked(*extension)
        first = min((min(abs(x-stop) for x in hit["x_mm"]) for hit in hits), default=None)
        path = dict(side=sign, span_mm=span, pin_blocked=blocked(*span),
                    extra_span_mm=extension, extra_blocked=hits, first_overlap_mm=first)
        paths.append(path)
        # Split the measured free length between the outside ear and the obstacle.
        # Recheck the complete axial sweep including this offset; the transverse
        # cover alone cannot establish the turn into the bore.
        offset = (first if first is not None else extra)/2
        if not path["pin_blocked"] and offset > margin+EPS:
            tail = stop+sign*offset
            stage = sorted((tail-sign*(end-start), tail))
            feed = [min(start, stage[0]), max(end, stage[1])]
            if not blocked(*feed):
                path.update(staged_pin_x_mm=stage, axial_envelope_x_mm=feed,
                            transverse=_cross_feed(models, bounds, yz, stage, diameter/2, margin))
    return dict(diameter_mm=diameter, axis_yz_mm=yz, length_mm=end-start, extra_mm=extra, paths=paths,
                bare_path=any(not p["pin_blocked"] for p in paths),
                extended_path=any(not (p["pin_blocked"] or p["extra_blocked"]) for p in paths),
                feed_margin_mm=margin, obstacle_count=len(bounds),
                transverse_candidates=[[p["side"], route["from_side_y"]] for p in paths
                                       for route in p.get("transverse", []) if route["envelope_clear"]],
                installation_verified=False)


def review(spec, pitch, q, base, raw, parts, extra, emit):
    d = spec.source
    if spec.row_y_mm not in pitch.rows_y_mm:
        raise ValueError("row not included in pitch request")
    trial, wall = size_blank(spec)
    registered = _mounted(_body(extra["anchor"], "Z")[0], q.anchor.pose[:3], copy=False)
    x = sum(p[0] for p in _bounds(registered))/2
    y, z = q.fixed_yz_mm
    frame = [[1., 0., 0., x], [0., -1., 0., y], [0., 0., -1., z+d.axle_z_mm], [0., 0., 0., 1.]]
    old = verify_clevis(extra["anchor"], source_to_local=matmul(invert_rigid(frame), q.anchor.pose),
                        **d.model_dump())
    data, proof = export_clevis(**trial.model_dump())
    before = _mounted(registered, invert_rigid(frame)[:3], copy=False)
    change = _difference(before, _body(data, "Z")[0])
    stock = trial.width_mm*trial.length_mm-d.width_mm*d.length_mm
    expected = stock*d.base_mm-(trial.width_mm-d.width_mm)*d.gap_mm*(d.base_mm-d.web_mm)
    added = change["added"]
    if (change["removed"]["count"] or added["truncated"]
            or not math.isclose(added["volume_mm3"], expected, abs_tol=EPS)
            or any(r["bounds_mm"][1][2] > d.base_mm+EPS for r in added["regions"])):
        raise ValueError("change outside the base or incorrect stock volume")
    emit("clevis.step", data)
    anchor = q.anchor.model_copy(update=dict(pose=frame))
    q = q.model_copy(update=dict(anchor=anchor, seat_row_y_mm=spec.row_y_mm))
    pitch = pitch.model_copy(update=dict(rows_y_mm=[spec.row_y_mm]))
    extra = dict(extra, anchor=data)
    rods = {}

    def capture(name, content):
        rods[name] = content
        emit(name, content)

    mechanism = design(pitch, q, base, raw, parts, extra, capture)
    row, = mechanism["rows"]
    fit = fit_screen(spec.fits)
    issues = [*row["issues"], *fit["issues"]]
    access = tooling = retention = finger = lead = None
    if "file" in row:
        updated = dict(extra, link_rod=rods[row["file"]])
        shapes, fixed, measured = assemble(q, base, raw, parts, updated)
        _, models = positions(q, base, shapes, fixed, row["mount"]["shift_mm"], 0.)
        if spec.pin_lead:
            from .pin_lead import redesign

            lead, modified = redesign(spec, models["axle"], row["anchor_yz_mm"], emit)
            issues.extend(lead["issues"])
            if modified is not None:
                models = dict(models, axle=modified)
        access = insertion(models, row["anchor_yz_mm"], d.gap_mm/2+d.ear_thickness_mm,
                           measured["axle_mm"], spec.tool_extra_mm, margin=spec.feed_margin_mm)
        if spec.tools:
            from .pin_transfer import screen_tools, transfer_steps

            tooling = screen_tools(models, access, spec.tools, spec.grip_case)
            if spec.finger_search and spec.finger_search.transport:
                # The ideal uniform beam omits the specified eccentric load.
                # Never publish a lighter-duty demo as an alternative in this case.
                tooling["screened_indices"] = []
                tooling["issues"] = [*tooling["issues"], "uniform_jaws_exclude_transport"]
            issues.extend(tooling["issues"])
            tooling["illustration"] = transfer_steps(models, access, spec.tools, tooling, emit)
        if spec.finger_search and (not lead or lead["eligible"]):
            from .finger_search import select

            finger = select(spec, models, access, emit, **({"lead": lead} if lead else {}))
            issues.extend(finger["issues"])
            if not spec.finger_search.transport:
                issues.append("finger_eccentric_load_missing")
            elif not spec.pin_drive:
                issues.append("slider_registration_missing")
            elif not spec.pin_entry:
                issues.append("three_bore_entry_missing")
        if spec.retainer:
            from .pin_retention import screen_retention

            retention = screen_retention(models, row["anchor_yz_mm"], **spec.retainer.model_dump(exclude={"basis"}))
            issues.extend(retention["issues"])
        if not access["transverse_candidates"]:
            issues.append("transverse_feed_unproven")
        if not access["bare_path"]:
            issues.append("pin_path_blocked")
        if not access["extended_path"]:
            issues.append("extended_path_blocked")
    else:
        issues.append("pin_path_not_checked")
    return dict(source=old, dimensions_mm=trial.model_dump(), trial=proof, change=change,
                trial_to_registered=frame, walls=wall, fit=fit, pin_access=access, issues=issues,
                tooling=tooling, retention=retention, finger=finger, pin_lead=lead, mechanism=mechanism,
                production_release=False)
