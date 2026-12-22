"""Change a bolt pattern on two new solids and replay the registered installation."""
import base64
import hashlib
import math

from ..backed_loads import _review_group
from ..drawing_scope import spec_digest
from ..ir import DrawingSpec, PartSpec
from ..ir.assembly_resolve import identity, invert_rigid
from ..ir.resolve import resolve_part
from ..selection_order import screening_only
from ..traverse_trial import _walls
from .backed_fastening import _export, _stack, _trial
from .backed_joint import measure_stack
from .backed_pattern import relocate_pattern
from .bench_export import _roundtrip
from .counterbore_plate import export_counterbore_plate
from .step_change import _difference
from .step_pair import _bounds


def _foot_trial(foot, solid, raw, sites, changed):
    (l, b, z), (r, t, end) = _bounds(solid)
    cx, cy = (l+r)/2, (b+t)/2
    frame = [[1., 0., 0., cx], [0., -1., 0., cy], [0., 0., -1., end], [0., 0., 0., 1.]]
    def local(x, y):
        return round(x-cx, 6), round(cy-y, 6)

    # Recover other simple through bores, never infer a thread from their diameter.
    spec = dict(Length=round(r-l, 6), Width=round(t-b, 6), Thick=round(end-z, 6),
                Corner=foot.corner_radius_mm)
    groups = {}
    for site in sites:
        key = site["clearance_bore_mm"], site["head_bore_mm"], site["recess_mm"]
        groups.setdefault(key, []).append(local(*site["axis_mm"]))
    for x, y, d, low, high in _walls(solid, 2):
        if math.dist((low, high), (z, end)) < 2e-6:
            groups.setdefault((d, 0., 0.), []).append(local(x, y))
    features = []
    for i, ((d, head, depth), positions) in enumerate(groups.items(), 1):
        spec[f"Bore{i}"] = d
        hole = dict(feature="hole", type="simple", name=f"Group{i}", positions=positions,
                    size=f"Bore{i}", face="top", depth="through")
        if head:
            spec[f"Head{i}"] = head
            spec[f"Depth{i}"] = depth
            hole.update(type="counterbore", counterbore=dict(diameter=f"Head{i}", depth=f"Depth{i}"))
        features.append(hole)
    part = PartSpec(name="MountFoot", title=foot.title, part_no=foot.part_no, material=foot.material,
                    surface_treatment=foot.surface_treatment, features=features, parameters=spec,
                    base=dict(type="extrude", thickness="Thick", profile=dict(
                        shape="rect", width="Length", height="Width", corner_radius="Corner")))
    drawing = DrawingSpec(model=part.name, sheet=foot.sheet, orientation="landscape", hole_table=False,
                          sections="auto", part_left_reserve_mm=25,
                          title_block=dict(Project=foot.project, revision="TRIAL", designer="AI"),
                          notes=["仅限新制配对试件，不得改钻原设备。" if changed else "原接口试件，装配方向待确认。",
                                 "仅复核局部几何，材料与承载待核，禁止投产。"])
    trial = export_counterbore_plate(resolve_part(part), raw, source_to_part=invert_rigid(frame))
    if not trial["passed"] or not trial["source_checked"]:
        raise ValueError("trial foot geometry differs from the measured member")
    use = dict(source=foot.part_no, quantity=1, part=part.model_dump(mode="json"),
               drawing=drawing.planning_payload(), issues=[])
    return dict(trial=trial, trial_to_assembly=frame, uses=[use])


def _restore(key, solid):
    reopened, raw = _roundtrip({key: solid})
    if not _difference(solid, reopened[key])["same_solid"]:
        raise ValueError(f"{key}: exported plate changed on readback")
    return reopened[key], raw


def _candidate(request, original, sites, neighbors, load, axes):
    t = request.template
    q = t.joint
    upper, lower, proof = relocate_pattern(original["clamped"], original["tapped"], sites,
                                            q.pilot_mm, axes, request.web_min_mm, q.internal.diameter_mm)
    members, raw, overrides = dict(original), {}, {}
    for key, shape in (("clamped", upper), ("tapped", lower)):
        members[key], raw[key] = _restore(key, shape)
        overrides[key] = dict(part=dict(file=f"memory/{key}.step", sha256=hashlib.sha256(raw[key]).hexdigest()),
                              pose=identity())
    updated = type(q).model_validate(dict(q.model_dump(), axes_mm=axes, **overrides))
    measured = measure_stack(**members, axes=updated.axes_mm, pilot_mm=q.pilot_mm, nominal_mm=q.internal.diameter_mm)
    inputs = t.model_copy(update={"joint": updated})
    report = _review_group(inputs, members, measured, neighbors, load)
    return report, proof, (members, raw, measured, updated)


@screening_only
def trial_patterns(request, load):
    template = request.template
    q = template.joint
    original, sites, neighbors = _stack(q, load)
    rows, best, selected = [], None, None
    result = dict(status="hold", interface=request.interface, basis=request.basis,
                  input_sha256=spec_digest(request.model_dump(mode="json")), patterns=rows, trial_index=None,
                  assembly_authorized=False, native_verified=False, strength_verified=False, thread_verified=False,
                  modify_existing_authorized=False, uses=[], jobs=[], export=None, comparison_complete=True,
                  pending=["machine_interface", "new_part_drawings", "mass_and_load_path", "ratings_and_fatigue",
                           "tool_and_clearance", "native_review", "cost_and_manufacture", *q.unresolved])
    for index, (pitch, axes) in enumerate(request.patterns()):
        row = dict(index=index, pitch_mm=pitch, axes_mm=axes, baseline=index == 0)
        rows.append(row)
        try:
            report, proof, bundle = _candidate(request, original, sites, neighbors, load, axes)
        except ValueError as exc:
            row.update(screening="not_verified", reason=str(exc))
            result["comparison_complete"] = False
            continue
        window = report["window"]
        row.update(proof=proof, screening=report["screening"], window=window, support=report["support"],
                   missing=report["missing"], issues=report["candidate"]["issues"],
                   pending=report["candidate"]["pending"], common_drivers=report["candidate"]["common_drivers"])
        if report["distribution"]:
            row["cases"] = [dict(case=c["case"], opening_N=c["envelope"]["opening_N"],
                                 shear_N=c["envelope"]["transverse_N"], opening_site=c["opening_site"],
                                 failures=[dict(site=s["site"], reasons=s["window"]["failures"])
                                           for s in c["sites"] if not s["window"]["feasible"]])
                            for c in report["distribution"]["cases"]]
        if report["screening"] != "trial_only":
            continue
        # A reserve comparison only chooses the specimen to inspect. It never approves an interface.
        if best is None or window["reserve_N"] > best:
            best, selected = window["reserve_N"], (index, bundle, report)
    if selected is None or rows[0]["screening"] == "not_verified":
        return result
    index, (members, raw, measured, updated), report = selected
    option = next(o for o in q.options if o.external.part_no == template.screw_code)
    replay, placed = _trial(updated, option, measured, members, neighbors, load)
    if replay != report["candidate"]:
        raise ValueError("selected trial differs on replay")
    assembly = _export({**members, **placed}, template.screw_code, measured[0])
    plates = {key: dict(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode(),
                        pose=identity()) for key, data in raw.items()}
    result.update(trial_index=index, review=report, export=dict(plates=plates, assembly=assembly))
    if request.foot:
        details = _foot_trial(request.foot, members["clamped"], raw["clamped"], measured, index != 0)
        result.update(details)
    return result
