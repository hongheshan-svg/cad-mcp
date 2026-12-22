"""Build only a registered, recompiled clevis and its A3 trial drawing."""
from hashlib import sha256
import math

from ..clevis_native import clevis_drawing, resolve_clevis
from ..ir import PartSpec
from ..ir.assembly_resolve import identity
from ..ir.clevis import _dimensions
from .checked_build import CheckedBuild
from .pitch_design import _encoded
from .station_input import _check
from . import sw_trial_pair


def _steps(part, resolved):
    p = resolved.parameters
    expect = dict(volume_mm3=resolved.volume_mm3, volume_tol_mm3=.001,
                  bbox_mm=[p["Length"], p["Width"], p["Height"]], bbox_tol_mm=.001)
    if part.material_density_kg_m3 is not None:
        expect.update(mass_kg=resolved.mass_kg, mass_tol_kg=1e-7)
    return [dict(spec=part.model_dump(mode="json"), expect=expect),
            dict(spec=clevis_drawing(part).planning_payload(), expect=dict(pdf_pages=1))]


def queue_for(data, native, digest):
    """Bind the plan to its request, reviewed operations and holds, not an export timestamp."""
    row, = data["mechanism"]["rows"]
    if row["issues"] or not row.get("file") or not data.get("pin_access"):
        return None
    part = PartSpec.model_validate(native["part"])
    resolved = resolve_clevis(part)
    steps = _steps(part, resolved)
    sheet = native["drawing_preflight"]
    _check(_dimensions(part) == data["dimensions_mm"] and data["source"]["same_solid"]
           and data["trial"]["same_solid"] and native["difference"]["same_solid"]
           and math.isclose(data["trial"]["volume_mm3"], resolved.volume_mm3, abs_tol=1e-6, rel_tol=1e-9)
           and native["checks"]["passed"] and sheet["status"] == "compiled" and sheet["checks"]["passed"]
           and native["drawing"] == steps[1]["spec"], "clevis geometry or sheet preflight mismatch")
    queue = dict(source_sha256=digest, steps=steps, operations=native["operations"], drawing_preflight=sheet,
                 issues=data["issues"], checks=native["checks"], production_release=False,
                 transverse_candidates=data["pin_access"].get("transverse_candidates", []))
    return dict(queue, plan_sha256=sha256(_encoded(queue)).hexdigest())


def _validate(queue, change_id, rehearse):
    from ..adapters.solidworks.compile import compile_part

    payload = {k: v for k, v in queue.items() if k != "plan_sha256"}
    _check(sha256(_encoded(payload)).hexdigest() == queue.get("plan_sha256"), "changed clevis queue")
    request = CheckedBuild(change_id=change_id, steps=queue["steps"], dry_run=False, rehearse=rehearse)
    part = request.steps[0].spec
    _check(isinstance(part, PartSpec), "expected a clevis part first")
    resolved = resolve_clevis(part)
    ops = [v.to_dict() for v in compile_part(part, resolved, holes_via="cut")]
    _check(request.steps == CheckedBuild(change_id=change_id, steps=_steps(part, resolved)).steps
           and _encoded(ops) == _encoded(queue["operations"]), "clevis steps or compiled operations changed")
    return request


def _part(adapter, spec, result, queue):
    """Read back the saved file as a solid. Equal stock and volume cannot prove hole positions."""
    from ..learn.clevis_body import verify_clevis

    p = spec.parameters
    x, y = p["Length"]/2, p["Width"]/2

    def verify(data):
        return verify_clevis(data, source_to_local=identity(), **_dimensions(spec))

    return sw_trial_pair.saved_solid(adapter, result, "clevis", [-x, x, -y, y, 0, p["Height"]], verify)


def build(service, file, digest, plan_sha256, change_id, pid, rehearse):
    from .clevis_design import _request, _run
    from .clevis_drawing import inspect_drawing

    holds = []

    def prepare():
        _, _, _, queue = _run(service, file, digest, lambda name, data: None)
        _check(queue is not None and queue["plan_sha256"] == plan_sha256, "clevis plan changed or withheld")
        holds.extend(queue["issues"])
        return queue

    def verify():
        _request(service.policy, file, digest)

    def validate(queue, change, rollback):
        adapter = service._target(service._session().target_id).adapter
        _check(adapter.holes_via == "cut", "clevis trial requires cut holes")
        return _validate(queue, change, rollback)

    result = sw_trial_pair.build(service, change_id, pid, rehearse, prepare, verify, validate=validate,
                                 inspect_part=_part, inspect_drawing=inspect_drawing, key="clevis_review")
    return dict(result, status="hold", issues=holds, gauge_only=False, installation_verified=False,
                retention_verified=False, continuous_assembly_clearance_verified=False)
