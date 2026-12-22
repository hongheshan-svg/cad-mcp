"""Locate a two-block rail trial on measured mounting planes in the drive frame."""
import math

from ..guide_substitution import _grid, _mid, _row
from ..ir import PartSpec
from ..ir.assembly_resolve import translate
from ..ir.resolve import resolve_part
from ..jaw_contact import _patch
from ..jaw_pickup import _planes
from ..rules import hole_edge_screen_mm
from ..standards import METRIC
from ..traverse_trial import _walls
from ..twin_guide import EPS, adapter_specs, grid, pitch_options
from ..twin_load import evaluate_loads
from .guide_travel import check_guide_travel
from .spacer_fit import flank_contacts
from .step_pair import _bounds, _common, _mounted, _require_solid, _volume
from .translation import _distance, check_translation
from .twin_load import moving_masses, plate_masses, revised_masses


def _cylinder(x, y, z, radius, depth):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, -1, 0)), radius, depth).Shape()


def _plate(spec, x, y, z):
    """Build an independent flat-plate gauge. Local (X,Y,Z) maps to drive (Z,X,Y)."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt
    from ..jaw_fit import _each

    part = resolve_part(PartSpec(**spec))
    b = part.bbox
    solid = BRepPrimAPI_MakeBox(gp_Pnt(x+b.ymin, y, z+b.xmin), gp_Pnt(x+b.ymax, y+b.zmax, z+b.xmax)).Shape()
    for h in part.holes:
        if not h.through or h.face != "top" or h.csink or h.slot:
            raise ValueError("unsupported adapter feature")
        for hole in h.instances:
            u, v = hole.uv
            for diameter, depth in [(h.drill, b.zmax), *([h.cbore] if h.cbore else [])]:
                tool = _cylinder(x+v, y+b.zmax+1, z+u, diameter/2, depth+1)
                cut, = _each(BRepAlgoAPI_Cut(solid, tool).Shape(), TopAbs_SOLID)
                solid = _require_solid(cut)
    if not math.isclose(_volume(solid), part.volume_mm3, abs_tol=1e-4, rel_tol=1e-8):
        raise ValueError("adapter gauge volume mismatch")
    return solid


def _seat(bottom, top, level):
    patch = _patch(list(_planes(bottom, 1, level)), list(_planes(top, -1, level)))
    if patch["area_mm2"] <= EPS or _common(bottom, top) > EPS:
        raise ValueError("missing seating area or clashing interface")
    return patch["area_mm2"]


def _datums(q, old, runners, plate, support):
    if len(runners) != 2:
        raise ValueError("require two mounted blocks")
    row = _row(old)
    x, floor = _mid(old, 0), _bounds(old)[0][1]
    _seat(support, old, floor)
    level = _bounds(runners[0])[1][1]
    centers = sorted(_mid(s, 2) for s in runners)
    mid = sum(centers)/2
    prior = dict(_grid(runners[0]), pitch_mm=centers[1]-centers[0])
    for body in runners:
        if abs(_mid(body, 0)-x) > EPS or abs(_bounds(body)[1][1]-level) > EPS:
            raise ValueError("unaligned original block pair")
        _seat(body, plate, level)
        actual = _grid(body)
        if any(abs(actual[k]-prior[k]) > EPS for k in actual):
            raise ValueError("original carriage grids differ")
    walls = _walls(plate, 1)
    for u, v in grid(prior["pitch_mm"], prior):
        if not any(math.dist([cx, cz, d, lo], [x+v, mid+u, METRIC[q.plate_thread][1], level]) < EPS
                   for cx, cz, d, lo, _ in walls):
            raise ValueError("original plate clearance pattern differs from trial assumption")
    holes = _walls(support, 1)
    if len(holes) > 512:
        raise ValueError("too many support bore walls")
    if not row["bore_mm"] or any(
            not any(math.dist([cx, cz, hi], [x, _bounds(old)[0][2]+offset, floor]) < EPS
                    and d < row["bore_mm"] for cx, cz, d, _, hi in holes) for offset in row["offsets_mm"]):
        raise ValueError("original support row is not registered to rail")
    return prior, x, mid, floor, level, [(cx-x, cz-mid, d/2) for cx, cz, d, _, _ in holes]


def _choose(q, report, prior, pattern, depth, study=None):
    # Keep the old pair span when possible. Compare rule findings first.
    options = []
    for i, row in enumerate(report["rows"]):
        if row["issues"]:
            continue
        specs = adapter_specs(q, prior, pattern, row["pitch_mm"], depth)
        findings = [item for plate in specs.values() for item in plate["rules"]]
        row["warnings"] = [f["rule"] for f in findings if f["severity"] == "warning"]
        if any(f["severity"] == "error" for f in findings):
            row["issues"].append("drawing_rule_error")
            continue
        if study is not None:
            extra = plate_masses(specs, q.installed_height_mm)
            loads = evaluate_loads(q.loads, q.loads.replacement, row["pitch_mm"], study["drive_xy_mm"],
                                   study.get("replacement_members", study["members"]), extra)
            row["load_peaks"] = loads["peaks"]
            if loads["component_limits_exceeded"]:
                row["issues"].append("load_component_limit")
                row["exceeded"] = loads["component_limits_exceeded"]
                continue
        options.append((len(row["warnings"]), abs(prior["pitch_mm"]-row["pitch_mm"]), i, specs))
    if not options:
        return None
    _, _, index, specs = min(options)
    return report["rows"][index], specs


def _spacer_screen(q, prior, specs, plate, x, y, z):
    """A centred shim wider than the existing groove may overlap the moving plate."""
    diameter = METRIC[q.plate_thread][1]
    width = prior["transverse_mm"]+diameter+2*hole_edge_screen_mm(diameter)
    result = dict(screen_width_mm=width, current_width_mm=q.spacer_width_mm)
    if width > q.spacer_width_mm+EPS:
        widened = PartSpec(**specs["Spacer"]["part"])
        widened.parameters["Width"] = width
        solid = _plate(widened.model_dump(mode="json"), x, y, z)
        result["wide_plate_overlap_mm3"] = _common(solid, plate)
    return result


def twin_trial(q, old, runners, plate, support, block, rail, stops, travel, reserve, *, capture=None, context=None,
               stop_check=None):
    prior, x, mid, floor, level, holes = _datums(q, old, runners, plate, support)
    pattern, row = _grid(block), _row(rail)
    depth = level-floor-q.installed_height_mm-q.spacer_thickness_mm
    if depth < METRIC[q.block_thread][3]+q.web_mm:
        raise ValueError("not enough adapter thickness for assumed counterbore shoulder")
    if abs(pattern["bore_mm"]-METRIC[q.block_thread][0]) > EPS:
        raise ValueError("block pilot differs from assumed size")
    if not row["bore_mm"] or abs(row["bore_mm"]-METRIC[q.rail_thread][1]) > EPS:
        raise ValueError("rail clearance or pilot not established")
    lo, hi = _bounds(support)
    if min(x-lo[0], hi[0]-x) < row["width_mm"]/2-EPS:
        raise ValueError("candidate exceeds support width")
    issues = ["new_support_row", "load_and_moments_unverified", "thread_and_access_unverified"]
    if (row["recess_mm"] < METRIC[q.rail_thread][2]-EPS
            or row["recess_depth_mm"] < METRIC[q.rail_thread][3]-EPS):
        issues.append("rail_screw_recess")
    if q.listed_length_mm and abs(q.listed_length_mm-row["length_mm"]) > EPS:
        issues.append("listed_length_mismatch")
    out = dict(basis=q.basis, original=prior, block=pattern, rail=row, listed_length_mm=q.listed_length_mm,
               travel_mm=travel, reserve_mm=reserve, datum_xyz_mm=[x, floor, mid],
               height_gap_mm=level-floor-q.installed_height_mm, issues=issues, trial=None, status="hold",
               sources=dict(support=q.sha256, block=q.block.sha256, rail=q.rail.sha256),
               load_verified=False, motion_authorized=False, purchase_authorized=False, production_release=False)
    originals = {f"Block{i+1}": s for i, s in enumerate(sorted(runners, key=lambda s: _mid(s, 2)))}
    contacts = out["flank_contacts"] = dict(original=flank_contacts(plate, originals),
                                             locating_function_verified=False)
    fit = None
    if q.spacer_fit:
        from .spacer_fit import fit_groove

        fit, revised = fit_groove(q, prior, plate, x, level)
        out["spacer_fit"] = fit
        if revised is None:
            issues.extend(fit["issues"])
            return out
        if stop_check is not None:
            fit["stop_check"] = stop_check(revised)
        if fit["cut_applied"]:
            issues.append("derived_plate_requires_review")
        plate = revised
        q = q.model_copy(update={"spacer_width_mm": fit["width_mm"]})
    review = out["pitch_review"] = pitch_options(q, prior, pattern, row, travel, reserve,
                                                [lo[2]-mid, hi[2]-mid], holes)
    study = None
    if q.loads:
        if context is None:
            raise ValueError("missing registered mass geometry")
        members, line = moving_masses(q.loads, context, out["datum_xyz_mm"])
        study = out["loads"] = dict(basis=q.loads.basis, omitted=q.loads.omitted, members=members,
                                    gravity_m_s2=q.loads.gravity_m_s2, drive_xy_mm=line,
                                    scope="two_point_reactions_axial_drive_no_local_pitch_or_yaw",
                                    load_verified=False, fatigue_verified=False, combined_rating_verified=False,
                                    original=evaluate_loads(q.loads, q.loads.original, prior["pitch_mm"], line, members))
        if fit and fit["cut_applied"]:
            study["replacement_members"] = revised_masses(members, context["plate_instance"], fit, out["datum_xyz_mm"])
        if q.loads.omitted:
            issues.append("incomplete_load_inventory")
        if q.loads.accessories:
            issues.append("accessory_mass_distribution_unverified")
        if not q.loads.replacement.limits:
            issues.append("replacement_component_limits_missing")
    choice = _choose(q, review, prior, pattern, depth, study)
    if choice is None:
        issues.append("no_trial_pitch")
        return out
    best, specs = choice
    pitch = best["pitch_mm"]
    if abs(pitch-prior["pitch_mm"]) > EPS:
        issues.append("block_spacing_changed")
    if best["warnings"]:
        issues.append("drawing_warnings")
    z = mid+best["trial_origin_mm"]
    holes_z = [z+t for t in row["offsets_mm"]]
    radius = float(q.rail_thread[1:])/2+q.web_mm
    for station in holes_z:
        envelope = _cylinder(x, floor, station, radius, q.support_depth_mm)
        if not math.isclose(_common(support, envelope), _volume(envelope), abs_tol=EPS, rel_tol=1e-7):
            issues.append("support_material_missing")
            break
    rail_shift = [x-_mid(rail, 0), floor-_bounds(rail)[0][1], z-_bounds(rail)[0][2]]
    track = _mounted(rail, translate(*rail_shift)[:3])
    top = floor+q.installed_height_mm
    adapter = _plate(specs["Adapter"]["part"], x, top, mid)
    spacer = _plate(specs["Spacer"]["part"], x, top+depth, mid)
    if study is not None:
        from .step_pair import _volume_center

        extra = study["added_plates"] = plate_masses(specs, q.installed_height_mm)
        for item, body in zip(extra, (adapter, spacer), strict=True):
            _, center = _volume_center(body)
            if math.dist(item["center_mm"], [center[0]-x, center[1]-floor, center[2]-mid]) > EPS:
                raise ValueError("adapter mass centre differs from trial solid")
        study["replacement"] = evaluate_loads(q.loads, q.loads.replacement, pitch, study["drive_xy_mm"],
                                              study.get("replacement_members", study["members"]), extra)
        study["couple_force_ratio_same_moment"] = prior["pitch_mm"]/pitch
    seats = dict(support=_seat(support, track, floor), adapter=_seat(adapter, spacer, top+depth),
                 spacer=_seat(spacer, plate, level))
    screen = _spacer_screen(q, prior, specs, plate, x, top+depth, mid)
    if screen.get("wide_plate_overlap_mm3", 0.) > EPS:
        issues.append("wider_spacer_hits_plate")
    moving = dict(Adapter=adapter, Spacer=spacer)
    shifts, runs = [], []
    for i, sign in enumerate((-1, 1)):
        shift = [x-_mid(block, 0), top-_bounds(block)[1][1], mid+sign*pitch/2-_mid(block, 2)]
        body = _mounted(block, translate(*shift)[:3])
        key = f"Block{i+1}"
        seats[key] = _seat(body, adapter, top)
        moving[key] = body
        shifts.append(shift)
        run = check_guide_travel(body, track, *travel, reserve)
        if not run["continuous_nonpenetration"]:
            issues.append(key+"_rail_"+run["status"])
        runs.append(run)
    points = [(0., 0., t) for t in travel]
    paths = dict(stops=check_translation(moving, {f"Stop{i}": s for i, s in enumerate(stops)}, points, EPS, 256),
                 support=check_translation(moving, dict(Support=support), points, EPS, 256),
                 rail=check_translation(dict(Adapter=adapter, Spacer=spacer, Plate=plate),
                                        dict(Rail=track), points, EPS, 256))
    if any(check["status"] != "clear" for check in paths.values()):
        issues.append("sweep_inconclusive_or_blocked")
    static = [_distance(track, s, (0., 0., 0.))[0] for s in stops]
    if min(static) <= EPS:
        issues.append("rail_stop_clearance")
    contacts["trial"] = flank_contacts(plate, moving)
    contacts["lost"] = [original for original in contacts["original"]
                        if not any(candidate["component"] == original["component"]
                                   and candidate["side"] == original["side"]
                                   and abs(candidate["plane_x_mm"]-original["plane_x_mm"]) <= EPS
                                   for candidate in contacts["trial"])]
    if contacts["lost"]:
        issues.append("original_block_flank_contact_lost")
    if contacts["trial"]:
        issues.append("trial_flank_contact_requires_review")
    if fit:
        fit["plate_gaps_mm"] = {k: _distance(s, plate, (0., 0., 0.))[0]
                                for k, s in moving.items() if k != "Spacer"}
        if min(fit["plate_gaps_mm"].values()) <= EPS:
            issues.append("non_spacer_plate_contact")
        if q.spacer_fit.export_step:
            from .spacer_fit import export_groove

            export_groove(fit, plate)
    if capture is not None:
        capture.update(moving, Plate=plate, Rail=track, Support=support)
    out["trial"] = dict(pitch_mm=pitch, rail_shift_mm=rail_shift, block_shifts_mm=shifts, spacer_screen=screen,
                        support_x_mm=x, support_z_mm=holes_z, support_drilled=False, rail_stop_gaps_mm=static,
                        support_envelope_radius_mm=radius, support_envelope_depth_mm=q.support_depth_mm,
                        plates=specs, seat_areas_mm2=seats, runs=runs, paths=paths)
    return out
