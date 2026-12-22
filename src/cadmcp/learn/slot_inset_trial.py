"""Bind an inset study to the actual plate and installed rod cross-sections."""
import base64
import hashlib
import math

from ..drawing_scope import spec_digest
from ..ir.resolve import resolve_part
from ..selection_order import screening_only
from ..slot_inset_trial import candidates, match_positions, modified_use, motion, positions
from ..traverse_trial import _walls
from .slot_bridge import _box
from .slot_inset_change import verify_slot_shift
from .step_access import _cylinder
from .step_change import _cut_solids
from .step_pair import _boolean_overlap, _bounds, _common, _mounted, _read
from .stepped_plate import export_stepped_plate


def _measure(matches, load):
    axes, sources, parts = {}, {}, []
    for m in matches:
        rod = m["rod"]
        ref = rod.hardware.part
        key = (ref.file, ref.sha256)
        if key not in sources:
            sources[key] = _read(load(ref))
        solid = _mounted(sources[key], rod.hardware.pose[:3])
        walls = [w for w in _walls(solid, 2, inner=False)
                 if w[3] <= m["start"] and w[4] >= m["stop"]]
        if len(walls) != 1:
            raise ValueError("expected one continuous axial shank across local thickness")
        x, y, d, low, high = walls[0]
        if rod.diameter_max_mm < d:
            raise ValueError("rod bound smaller than measured diameter")
        # Any extra material within the full stock slab could invalidate a
        # capsule calculation, even below a local step at a single position.
        a, b = _bounds(solid)
        slab = _box(a[0]-1, b[0]+1, a[1]-1, b[1]+1, 0., m["stop"])
        volume, inside = _boolean_overlap(solid, slab)
        tool = _cylinder((x, y, 0.), (0., 0., 1.), rod.diameter_max_mm/2, -1., m["stop"]+1)
        if not volume or _cut_solids(inside, tool):
            raise ValueError("hardware outside the declared shank envelope within plate thickness")
        for other in parts:
            if _common(solid, other):
                raise ValueError("fixed hardware overlaps")
        parts.append(solid)
        axes[m["name"]] = dict(axis_mm=[x, y], diameter_mm=d, span_mm=[low, high], sha256=ref.sha256)
    return axes


@screening_only
def design_inset(q, load, revised=None):
    report = dict(input_sha256=spec_digest(q.model_dump(mode="json")), status="hold", basis=q.basis,
                  requested_mm=q.target_mm, native_verified=False, strength_verified=False,
                  assembly_verified=False, motion_authorized=False, issues=[], uses=[], jobs=[])
    original = load(q.original)
    part = resolve_part(q.baseline.part)
    check = export_stepped_plate(part, original)
    check.pop("step_base64")
    report["baseline"] = check
    if not check["passed"]:
        report["issues"].append("baseline_geometry_mismatch")
        return report
    matches = match_positions(q, part)
    axes = report["rods"] = _measure(matches, load)
    plan = report["search"] = candidates(q, part, matches, axes)
    chosen = plan["chosen"]
    if not chosen:
        report["issues"].append("no_common_travel_and_web")
        return report
    if chosen["inset_mm"] == 0:
        report["status"] = "retain_baseline"
        return report
    amount = chosen["inset_mm"]
    use = modified_use(q, amount)
    after = resolve_part(use.part)
    moves = positions(matches, amount)
    trial = export_stepped_plate(after)
    payload = trial.pop("step_base64")
    raw = base64.b64decode(payload, validate=True)
    if hashlib.sha256(raw).hexdigest() != trial["sha256"]:
        raise ValueError("inset STEP digest mismatch")
    report.update(moves=moves, trial=trial, travel=motion(q, matches, axes, amount))
    verification = report["change"] = verify_slot_shift(original, raw, moves)
    if not verification["passed"] or not math.isclose(check["volume_mm3"], trial["volume_mm3"],
                                                      abs_tol=1e-5, rel_tol=1e-10):
        report["issues"].append("unexpected_slot_change")
        return report
    if revised is not None:
        actual = load(revised)
        saved = report["revised"] = verify_slot_shift(original, actual, moves)
        if saved["passed"]:
            saved["matches_trial"] = export_stepped_plate(after, actual)["passed"]
        if not saved.get("matches_trial"):
            report["issues"].append("revised_geometry_mismatch")
            return report
    trial["step_base64"] = payload
    report["uses"] = [dict(source=use.source, quantity=use.quantity, part=use.part.model_dump(mode="json"),
                           drawing=use.drawing.planning_payload(), issues=[])]
    return report
