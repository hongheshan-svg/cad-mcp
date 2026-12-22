"""Extract an editable two-level trial plate and compare it with its source and optional re-export."""
import math

from ..drawing_scope import spec_digest
from ..ir.assembly_resolve import invert_rigid, matmul
from ..ir.resolve import resolve_part
from ..recessed_trial import trial_spec
from ..selection_order import screening_only
from ..traverse_trial import _walls
from .locator_walls import _items
from .recessed_plate import export_recessed_plate
from .recessed_slots import recessed_slots
from .step_pair import _bounds, _mounted, _read


def _cut(body, bounds):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_VERTEX

    (l, b, z), (r, t, _) = bounds
    vertices = [BRep_Tool.Pnt_s(v).Coord() for v in _items(body, TopAbs_VERTEX, "Vertex")]
    rim = {(round(x, 6), round(y, 6)) for x, y, h in vertices if abs(h-z) < 1e-6
           and min(abs(x-l), abs(x-r), abs(y-b), abs(y-t)) < 1e-6}
    offsets = {round(min(abs(x-l), abs(x-r))+min(abs(y-b), abs(y-t)), 6) for x, y in rim}
    if len(rim) != 8 or len(offsets) != 1 or not 0 < min(offsets) < min(r-l, t-b)/2:
        raise ValueError("expected four equal 45 degree corner cuts")
    return offsets.pop()


@screening_only
def design_recessed_trial(q, load, revised=None):
    raw = load(q.plate.part)
    body = _mounted(_read(raw), q.plate.pose[:3])
    bounds = _bounds(body)
    slots = recessed_slots(body)
    use, matrix, issues = trial_spec(q, bounds, _cut(body, bounds), slots, _walls(body, 2))
    resolved = resolve_part(use.part)
    rebuilt = export_recessed_plate(resolved, raw, source_to_part=matmul(matrix, q.plate.pose))
    report = dict(status="hold", issues=issues, trial=rebuilt, uses=[], jobs=[], native_verified=False,
                  thread_verified=False, strength_verified=False, motion_authorized=False,
                  input_sha256=spec_digest(q.model_dump(mode="json")), trial_to_assembly=invert_rigid(matrix),
                  model_mass_kg=resolved.mass_kg, density_kg_m3=resolved.density)
    if not rebuilt["source_checked"] or not rebuilt["passed"]:
        issues.append("source_geometry_mismatch")
        rebuilt.pop("step_base64", None)
        return report
    if revised is not None:
        result = report["revised"] = export_recessed_plate(resolved, load(revised), source_to_part=None)
        result.pop("step_base64", None)
        if not result["source_checked"] or not result["passed"]:
            issues.append("revised_geometry_mismatch")
            rebuilt.pop("step_base64", None)
            return report
    note = q.printed_mass
    if note:
        diff = resolved.mass_kg-note.mass_kg
        implied = note.mass_kg*1e9/resolved.volume_mm3
        if not math.isfinite(implied):
            raise ValueError("non-finite apparent density")
        match = abs(diff) <= note.increment_kg/2+1e-10
        report["mass_review"] = dict(printed_kg=note.mass_kg, increment_kg=note.increment_kg,
                                     delta_kg=diff, compatible_with_rounding=match,
                                     implied_density_kg_m3=implied, density_verified=False)
        if not match:
            issues.append("printed_mass_disagreement")
            use.drawing.notes.insert(-1, f"旧图质量{note.mass_kg:g} kg与模型不符，密度待核。")
    report["uses"] = [dict(source=use.source, quantity=use.quantity, part=use.part.model_dump(mode="json"),
                           drawing=use.drawing.planning_payload(), issues=[])]
    return report
