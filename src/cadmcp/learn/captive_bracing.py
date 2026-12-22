"""Check the loose trial separately from rear access inside the registered equipment."""
import base64
import hashlib
import math

from ..backed_loads import _review_group
from ..captive_bracing import fit_limits
from ..drawing_scope import spec_digest
from ..ir import PartSpec
from ..ir.assembly_resolve import identity
from ..ir.resolve import resolve_part
from ..pin_bracing import pin_sites
from ..selection_order import screening_only
from .backed_fastening import _export, _stack, _trial
from .backed_pins import pin_layout
from .captive_pins import captive_layout
from .pin_bracing import _check_path, _evaluate, _match
from .step_pair import _bounds
from .step_scene import _enclosing_box
from .translation import check_translation
from .trial_flange_pin import export_flange_pin, flange_pin_use


def _rear_path(proof, q, obstacles):
    for key, size in (("shaft_sweep_z_mm", q.diameter_mm), ("head_sweep_z_mm", q.flange_diameter_mm)):
        _check_path(dict(sites=[dict(s, sweep_z_mm=s[key]) for s in proof["sites"]]), size, obstacles)


def _access(q, original, neighbors, length):
    if q.service == "loose_bench":
        return dict(status="bench_only")
    if q.service == "unknown" or not neighbors:
        return dict(status="unknown")
    # The backing, once unfastened, must leave at least the entire pin length
    # behind the receiver. No assumption about removing other fixed obstacles.
    travel = length+q.deviations.length_pm_mm+q.service_clearance_mm
    return check_translation({"backing": original["backing"]}, {k: v[0] for k, v in neighbors.items()},
                             [(0., 0., 0.), (0., 0., travel)], q.service_clearance_mm, 1024)


def _layout(q, layout, center, original, neighbors, load, limits, length, *, rear_at_datum=True):
    joint = q.template.joint
    sites = pin_sites(layout, center, q.gap_mm)
    drilled, _, pilot = pin_layout(original["clamped"], original["tapped"], sites, q.diameter_mm,
                                   q.projection_mm, q.insertion_mm, q.web_min_mm, q.side_margin_mm,
                                   backing=original["backing"])
    board, pins, proof = captive_layout(
        original["clamped"], drilled, original["backing"], pilot, q.diameter_mm,
        q.flange_diameter_mm, q.flange_thickness_mm, q.seat_depth_mm, length, q.web_min_mm,
        head_bore_mm=q.seat_diameter_mm, side_margin_mm=q.side_margin_mm)
    for pin in proof["sites"]:
        for axis in joint.axes_mm:
            web = math.dist(axis, pin["axis_mm"])-(q.seat_diameter_mm+joint.internal.diameter_mm)/2
            if web < q.web_min_mm-1e-6:
                raise ValueError("insufficient rear web to nominal thread")
    if rear_at_datum:
        _rear_path(proof, q, neighbors)
    worst = q.model_copy(update=dict(projection_mm=limits["projection_mm"][1],
                                     insertion_mm=limits["minimum_guide_mm"], gap_mm=limits["side_gap_mm"][1]))
    return _evaluate(worst, layout, original, neighbors, load, board, pins, proof)


@screening_only
def plan_captive_bracing(q, load):
    t = q.template
    original, sites, neighbors = _stack(t.joint, load)
    low, high = _bounds(original["tapped"])
    thick = high[2]-low[2]
    length = thick+q.projection_mm
    limits = fit_limits(q, thick)
    access = _access(q, original, neighbors, length)
    baseline = _review_group(t, original, sites, neighbors, load)
    report = dict(status="hold", evidence="trial", basis=q.basis, baseline=baseline, layouts=[],
                  input_sha256=spec_digest(q.model_dump(mode="json")), export=None, jobs=[], uses=[],
                  limits=limits, service=q.service, backing_motion=access, total_length_mm=length,
                  pending=["real_side_faces_and_tooling", "fit_and_tilt", "pin_and_flange_ratings",
                           "service_loads", "backing_fasteners_and_release", "extraction_tool_access",
                           "complete_machine", "new_receiver_only", "native_review", "cost_and_assembly",
                           *baseline["missing"]], native_verified=False, strength_verified=False,
                  assembly_authorized=False, modify_existing_authorized=False, service_verified=False)
    if access["status"] not in ("bench_only", "clear"):
        report["pending"].append("backing_motion")
        return report
    if not baseline["distribution"]:
        return report
    center = baseline["distribution"]["center_mm"]
    for layout in q.layouts:
        try:
            row, bundle = _layout(q, layout, center, original, neighbors, load, limits, length)
        except ValueError as exc:
            report["layouts"].append(dict(code=layout.code, screening="not_verified", reason=str(exc)))
            continue
        report["layouts"].append(row)
        if limits["conflicts"]:
            row["screening"] = "conflict"
        if row["screening"] != "trial_only" or q.export_code != layout.code:
            continue
        proof = row["geometry"]
        group, members, measured, pins, environment, raw, candidate = bundle
        option = next(o for o in group.options if o.external.part_no == t.screw_code)
        replay, bolts = _trial(group, option, measured, members, environment, load)
        if replay != candidate:
            raise ValueError("changed screw or tool evidence on replay")
        obstacles = {**neighbors, **{k: (s, _enclosing_box(s)) for k, s in bolts.items()}}
        _rear_path(proof, q, obstacles)
        use = flange_pin_use(part_no=q.pin_part_no, diameter_mm=q.diameter_mm, length_mm=length,
                             flange_diameter_mm=q.flange_diameter_mm, flange_thickness_mm=q.flange_thickness_mm,
                             quantity=len(pins), material=q.pin_material, source=q.pin_part_no)
        pin = export_flange_pin(resolve_part(PartSpec.model_validate(use["part"])))
        _match(use, pin, row, pins)
        assembly = _export({**members, **bolts, **pins}, t.screw_code, measured[0])
        assembly.update(scope="three_members_screws_and_captive_pins", layout=layout.code)
        board = dict(step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                     pose=identity(), thread_verified=False)
        report.update(export=dict(pin=pin, receiver=board, assembly=assembly), uses=[use])
    return report
