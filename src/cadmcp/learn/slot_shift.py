"""Rebuild selected folded-angle slots and verify the independent STEP readback."""
import base64
import math

from ..ir import PartSpec
from ..ir.assembly_resolve import apply, invert_rigid, matmul
from ..ir.resolve import resolve_part
from .folded_angle import export_angle
from .slot_revision import _slots, compare_slots
from .step_access import _cylinder
from .step_change import _difference
from .step_pair import _overlap, _read

_TOL = 1e-5


def _verify_reference(reference, mount):
    bores = [row for row, _ in _slots(_read(reference), kind="round")]
    for rim in mount.rims:
        matches = []
        for bore in bores:
            if abs(bore["width_mm"]-2*rim.radius_mm) > _TOL:
                continue
            a, b = (m["center_mm"] for m in bore["openings"])
            if any(math.dist(rim.contact_mm, p) <= _TOL and math.dist(rim.back_mm, q) <= _TOL
                   for p, q in ((a, b), (b, a))):
                matches.append(bore)
        if len(matches) != 1:
            raise ValueError("reference STEP does not confirm a unique mounting bore for "+rim.name)
        bores.remove(matches[0])


def _identity(row):
    return row["name"], row["index"]


def _matches(a, b):
    return (math.dist(a["center_mm"], b["center_mm"]) <= _TOL
            and all(abs(a[k]-b[k]) <= _TOL for k in ("width_mm", "length_mm")))


def _shifted(spec, resolved, selected, delta, number):
    data = spec.model_dump(mode="json")
    data.update(name=spec.name+"_ShiftTrial", part_no=number)
    holes = {h.name: h for h in resolved.holes}
    features = {f["name"]: f for f in data["features"] if f["feature"] == "hole"}
    for name, i in selected:
        f = features[name]
        face = f["face"]
        axes = (0, 1) if face in ("top", "bottom") else (0, 2) if face in ("front", "back") else (1, 2)
        for j, axis in enumerate(axes):
            d = delta[axis]
            if abs(d) < 1e-10:
                continue
            override = f["position_overrides"].get(str(i+1))
            if override and override[j] is not None:
                point = override
            elif i < len(f["positions"]):
                point = f["positions"][i]
            else:  # Freeze only the moved coordinate of a generated pattern instance.
                override = f["position_overrides"].setdefault(str(i+1), [None, None])
                override[j] = round(holes[name].instances[i].uv[j]+d, 10)
                continue
            point[j] = f"({point[j]})+({d:.12g})"
    return PartSpec.model_validate(data)


def _probe(mount, original, rebuilt, slots):
    transform = matmul(invert_rigid(mount.plate_to_assembly_mm), mount.reference_to_assembly_mm)
    rows = []
    for rim, index in zip(mount.rims, slots, strict=True):
        point = apply(transform, rim.contact_mm)
        back = apply(transform, rim.back_mm)
        axis = [(a-b)/math.dist(point, back) for a, b in zip(point, back)]
        rod = _cylinder(point, axis, mount.trial_rod_diameter_mm/2, -.01, index["depth_mm"]+.01)
        rows.append(dict(name=rim.name, before_mm3=_overlap(original, rod)[0],
                         after_mm3=_overlap(rebuilt, rod)[0]))
    return rows


def rebuild(before, after, result, reference, mount, spec, request):
    report = dict(geometry_verified=False, production_release=False, native_verified=False, issues=[])
    issues = report["issues"]
    plan = result["mount"]["before"].get("slot_shift_trial")
    if not plan:
        issues.append("no_supported_shift")
        return report, None
    lo, hi = plan["shift_interval_mm"]
    step = request.grid_mm
    distance = round((lo+hi)/(2*step))*step
    if not lo < distance < hi or abs(distance) <= _TOL:
        issues.append("no_grid_shift")
        return report, None
    vector = [distance*x for x in plan["transverse_axis_plate"]]
    _verify_reference(reference, mount)
    original = _read(before)
    resolved = resolve_part(spec)
    nominal = export_angle(resolved)
    if not _difference(original, _read(base64.b64decode(nominal["step_base64"])))["same_solid"]:
        raise ValueError("baseline job does not reconstruct before STEP")
    moved = [result["before"][i] for i in plan["slot_indices"]]
    selected = set()
    for row in moved:
        matches = [s for s in nominal["slots"] if _matches(row, s)]
        if len(matches) != 1 or _identity(matches[0]) in selected:
            raise ValueError("ambiguous slot identity")
        selected.add(_identity(matches[0]))
    part = _shifted(spec, resolved, selected, vector, request.part_no)
    trial = export_angle(resolve_part(part))
    raw = base64.b64decode(trial["step_base64"])
    rebuilt = _read(raw)
    by_id = {_identity(s): s for s in trial["slots"]}
    for slot in nominal["slots"]:
        key = _identity(slot)
        offset = vector if key in selected else (0, 0, 0)
        expected = dict(slot, center_mm=[a+b for a, b in zip(slot["center_mm"], offset)])
        if key not in by_id or not _matches(by_id[key], expected):
            raise ValueError("rebuilt slot identity or displacement changed")
    diff = compare_slots(before, raw, mount)
    if (len(diff["removed"]) != len(selected) or len(diff["added"]) != len(selected)
            or "unexplained_geometry" in diff["issues"]):
        issues.append("unexpected_rebuild_change")
    check = diff["mount"]["after"]
    issues.extend(check["issues"])
    measured = [row for row, _ in _slots(rebuilt, measure_web=True)]
    webs = []
    for key in sorted(selected):
        row, = [r for r in measured if _matches(r, by_id[key])]
        web = min(value for m in row["openings"] for value in m["web_mm"].values() if value is not None)
        webs.append(dict(name=key[0], index=key[1], min_web_mm=web))
        if web+1e-7 < request.min_web_mm+request.web_loss_mm:
            issues.append("insufficient_web")
    probes = _probe(mount, original, rebuilt, moved)
    if any(p["after_mm3"] > 1e-7 for p in probes):
        issues.append("nominal_rod_overlap")
    matches_after = None if after == before else _difference(_read(after), rebuilt)["same_solid"]
    if matches_after is False:
        issues.append("after_step_mismatch")
    report.update(geometry_verified=not issues, issues=sorted(set(issues)), matches_after=matches_after,
                  shift_plate_mm=vector, slots=webs, nominal_rod_overlap=probes, travel=check.get("travel"),
                  bounded=check.get("bounded"), sha256=trial["sha256"],
                  residual_after_slot_fill=diff["residual_after_slot_fill"])
    if request.export_step:
        report["step_base64"] = trial["step_base64"]
    return report, part
