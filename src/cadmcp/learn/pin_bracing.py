"""Rebuild side-pin support options without moving the clamped equipment."""
import base64
import hashlib
import math

from ..backed_loads import _review_group
from ..drawing_scope import spec_digest
from ..ir import PartSpec
from ..ir.assembly_resolve import identity, translate
from ..ir.resolve import resolve_part
from ..pin_bracing import check_ratio, pin_sites
from ..selection_order import screening_only
from .backed_fastening import _export, _stack, _trial
from .backed_joint import _gauge, measure_stack
from .backed_patterns import _restore
from .backed_pins import pin_layout
from .stack_access import _hit
from .step_change import _difference
from .step_pair import _mounted, _read
from .step_scene import _enclosing_box, _near
from .trial_pin import export_trial_pin, pin_use


def _check_path(proof, diameter, obstacles):
    for site in proof["sites"]:
        sweep = _gauge(site["axis_mm"], diameter, *site["sweep_z_mm"])
        box = _enclosing_box(sweep)
        for name, (solid, bounds) in obstacles.items():
            if _near(box, bounds) and _hit(sweep, solid, 0., 1)["status"] != "separated":
                raise ValueError(f"pin insertion not clear at {site['axis_mm']} beside {name}")


def _study(q, layout, center, original, neighbors, load):
    t = q.template
    joint = t.joint
    sites = pin_sites(layout, center, q.gap_mm)
    board, pins, proof = pin_layout(original["clamped"], original["tapped"], sites, q.diameter_mm,
                                     q.projection_mm, q.insertion_mm, q.web_min_mm, q.side_margin_mm,
                                     backing=original["backing"])
    for pin in proof["sites"]:
        for axis in joint.axes_mm:
            web = math.dist(axis, pin["axis_mm"])-(q.diameter_mm+joint.internal.diameter_mm)/2
            if web < q.web_min_mm-1e-6:
                raise ValueError("insufficient wall to nominal thread diameter")
    _check_path(proof, q.diameter_mm, neighbors)
    return _evaluate(q, layout, original, neighbors, load, board, pins, proof)


def _evaluate(q, layout, original, neighbors, load, board, pins, proof):
    t = q.template
    joint = t.joint
    revised, raw = _restore("tapped", board)
    members = dict(original, tapped=revised)
    measured = measure_stack(**members, axes=joint.axes_mm, pilot_mm=joint.pilot_mm,
                             nominal_mm=joint.internal.diameter_mm)
    pinned = {f"pin{i+1}": solid for i, solid in enumerate(pins)}
    environment = {**neighbors, **{k: (s, _enclosing_box(s)) for k, s in pinned.items()}}
    data = joint.model_dump()
    data["tapped"] = dict(part=dict(file="memory/receiver.step", sha256=hashlib.sha256(raw).hexdigest()),
                          pose=identity())
    group = type(joint).model_validate(data)
    review = _review_group(t.model_copy(update={"joint": group}), members, measured, environment, load)
    candidate = review["candidate"]
    row = dict(code=layout.code, geometry=proof, unassisted=review["screening"],
               issues=candidate["issues"], pending=candidate["pending"], common_drivers=candidate["common_drivers"],
               screening="geometry_blocked", samples=[])
    if review["distribution"] is None:
        return row, None
    samples = row["samples"] = [check_ratio(q, layout, review, proof, ratio) for ratio in q.stiffness_ratios]
    row.update(screening=next((s for s in ("conflict", "incomplete") if any(r["screening"] == s for r in samples)),
                              "trial_only"), peak_pin_N=max(s["peak_pin_N"] for s in samples),
               reserve_N=min(s["reserve_N"] for s in samples))
    return row, (group, members, measured, pinned, environment, raw, candidate)


def _specimen(q, row, pins):
    use = pin_use(part_no=q.pin_part_no, diameter_mm=q.diameter_mm, length_mm=q.projection_mm+q.insertion_mm,
                  quantity=len(pins), material=q.pin_material, source=row["code"])
    pin = export_trial_pin(resolve_part(PartSpec.model_validate(use["part"])))
    return _match(use, pin, row, pins)


def _match(use, pin, row, pins):
    body = _read(base64.b64decode(pin["step_base64"], validate=True))
    for site, solid in zip(row["geometry"]["sites"], pins.values(), strict=True):
        frame = translate(*site["axis_mm"], site["pin_z_mm"][0])
        if not _difference(solid, _mounted(body, frame[:3]))["same_solid"]:
            raise ValueError("pin trial differs from the inserted geometry")
        site["pin_to_assembly"] = frame
    return use, pin


@screening_only
def plan_pin_bracing(q, load):
    t = q.template
    original, sites, neighbors = _stack(t.joint, load)
    baseline = _review_group(t, original, sites, neighbors, load)
    report = dict(status="hold", evidence="trial", basis=q.basis, baseline=baseline, layouts=[],
                  input_sha256=spec_digest(q.model_dump(mode="json")), export=None, jobs=[], uses=[],
                  pending=["real_side_faces_and_tooling", "gap_fit_and_engagement", "support_stiffness",
                           "pin_ratings_and_retention", "lift_and_fatigue", "service_loads", "new_receiver_only",
                           "native_review", "cost_and_assembly", *baseline["missing"]],
                  native_verified=False, strength_verified=False, assembly_authorized=False,
                  modify_existing_authorized=False)
    if not baseline["distribution"]:
        return report
    center = baseline["distribution"]["center_mm"]
    for layout in q.layouts:
        try:
            row, bundle = _study(q, layout, center, original, neighbors, load)
        except ValueError as exc:
            report["layouts"].append(dict(code=layout.code, screening="not_verified", reason=str(exc)))
            continue
        report["layouts"].append(row)
        if row["screening"] != "trial_only" or q.export_code != layout.code:
            continue
        group, members, measured, pins, environment, raw, candidate = bundle
        option = next(o for o in group.options if o.external.part_no == t.screw_code)
        replay, bolts = _trial(group, option, measured, members, environment, load)
        if replay != candidate:
            raise ValueError("changed screw or tool evidence on replay")
        use, pin = _specimen(q, row, pins)
        assembly = _export({**members, **bolts, **pins}, t.screw_code, measured[0])
        assembly.update(scope="three_members_screws_and_side_pins", layout=layout.code)
        board = dict(step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                     pose=identity(), thread_verified=False)
        report.update(export=dict(pin=pin, receiver=board, assembly=assembly), uses=[use])
    return report
