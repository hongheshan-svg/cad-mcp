"""Bind the selected finger to its sizing inputs and check a saved SW trial pair."""
from hashlib import sha256

from ..ir import PartSpec
from ..ir.resolve import resolve_part
from ..jaw_finger import _parameters, finger_drawing, finger_spec
from .checked_build import CheckedBuild
from .pitch_design import _encoded
from .station_input import _check
from . import sw_trial_pair


def _steps(part):
    v = _parameters(part)
    resolved = resolve_part(part)
    expect = dict(volume_mm3=resolved.volume_mm3, volume_tol_mm3=.001, bbox_tol_mm=.001,
                  bbox_mm=[v["reach_mm"]+v["mount_mm"]+v["nose_mm"], v["width_mm"], v["root_mm"]])
    if part.material_density_kg_m3 is not None:
        expect.update(mass_kg=resolved.mass_kg, mass_tol_kg=1e-7)
    return [dict(spec=part.model_dump(mode="json"), expect=expect),
            dict(spec=finger_drawing(part).planning_payload(), expect=dict(pdf_pages=1))]


def queue_for(data, digest):
    finger = data.get("finger")
    if not finger or not finger["eligible"] or finger["issues"]:
        return None
    native = finger["native"]
    part = PartSpec.model_validate(native["part"])
    candidate = finger["rows"][finger["eligible"][0]]
    dims = _parameters(part)
    steps = _steps(part)
    _check(dims == finger["dimensions"] and not candidate["issues"] and candidate["routes"]
           and candidate["root_mm"] == dims["root_mm"] and candidate["transition_mm"] == dims["transition_mm"]
           and finger["proof"]["same_solid"] and finger["handoff"]["readback"]
           and native["difference"]["same_solid"] and native["checks"]["passed"]
           and native["drawing_preflight"]["checks"]["passed"] and native["drawing"] == steps[1]["spec"],
           "unverified finger plan")
    payload = dict(steps=steps, source_sha256=digest, operations=native["operations"],
                   drawing_preflight=native["drawing_preflight"], issues=data["issues"], production_release=False)
    return dict(payload, plan_sha256=sha256(_encoded(payload)).hexdigest())


def _validate(queue, change_id, rehearse):
    from ..adapters.solidworks.compile import compile_part

    payload = {k: v for k, v in queue.items() if k != "plan_sha256"}
    _check(sha256(_encoded(payload)).hexdigest() == queue.get("plan_sha256"), "changed finger queue")
    supplied = CheckedBuild(change_id=change_id, steps=queue["steps"])
    spec = supplied.steps[0].spec
    _check(isinstance(spec, PartSpec), "expected a finger first")
    part = finger_spec(part_no=spec.part_no, material=spec.material,
                       material_density_kg_m3=spec.material_density_kg_m3, **_parameters(spec))
    request = CheckedBuild(change_id=change_id, steps=_steps(part), dry_run=False, rehearse=rehearse)
    ops = [op.to_dict() for op in compile_part(part, resolve_part(part), holes_via="cut")]
    _check(request.steps == supplied.steps and _encoded(ops) == _encoded(queue["operations"]),
           "changed finger steps or operations")
    return request


def _part(adapter, spec, result, queue):
    from ..learn.jaw_finger import make_finger
    from ..learn.step_change import _difference
    from ..learn.step_leaf import _measure

    v = _parameters(spec)
    half = v["width_mm"]/2
    expected = [-v["nose_mm"], v["reach_mm"]+v["mount_mm"], -half, half, 0., v["root_mm"]]

    def verify(data):
        bodies = []
        _measure(1, data, _capture=bodies, max_count=1)
        body, = bodies
        diff = _difference(make_finger(**v), body)
        return dict(same_solid=diff["same_solid"], solid_count=1, sha256=sha256(data).hexdigest())

    return sw_trial_pair.saved_solid(adapter, result, "finger", expected, verify)


def build(service, file, digest, plan_sha256, change_id, pid, rehearse):
    from .clevis_design import _request, _run
    from .finger_drawing import inspect_drawing

    def prepare():
        _, data, _, _ = _run(service, file, digest, lambda name, raw: None)
        queue = queue_for(data, digest)
        _check(queue is not None and queue["plan_sha256"] == plan_sha256, "finger plan changed or withheld")
        return queue

    def verify():
        _request(service.policy, file, digest)

    def validate(queue, change, rollback):
        adapter = service._target(service._session().target_id).adapter
        _check(adapter.holes_via == "cut", "finger trial requires cut holes")
        return _validate(queue, change, rollback)

    result = sw_trial_pair.build(service, change_id, pid, rehearse, prepare, verify, validate=validate,
                                 inspect_part=_part, inspect_drawing=inspect_drawing, key="finger_review")
    return dict(result, status="hold", single_finger_only=True, installation_verified=False,
                gripping_force_verified=False)
