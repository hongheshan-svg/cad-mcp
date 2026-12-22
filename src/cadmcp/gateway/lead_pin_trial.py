"""Build an isolated pin and a single-view SW 2024 trial drawing on the pinned host."""
from hashlib import sha256
from pathlib import Path

from ..changeset import _sha256
from ..errors import CadError, CHECKS_NOT_PASSED
from ..ir import DrawingSpec
from ..lead_pin_native import compile_lead_pin
from . import sw_trial_pair
from .checked_build import CheckedBuild
from .pitch_design import _encoded
from .station_input import _check


def queue_for(data, digest):
    from .clevis_design import _pin_steps

    finger = data.get("finger") or {}
    dwell = finger.get("transition") or {}
    if not dwell.get("screened") or finger.get("issues") or not (trial := _pin_steps(data)):
        return None
    lead = data["pin_lead"]
    row, name, route = dwell["selected"]
    gauge = finger["entry"]["gauge"]
    case, = [r for r in dwell["results"] if r["row"] == row and r["drive"] == name]
    _check(not case["issues"] and case["throat"]["passed"]
           and any(p["index"] == route and not p["issues"] for p in case["routes"])
           and finger["eligible"][0] == row and route in finger["rows"][row]["routes"]
           and gauge["readback"] and gauge["row"] == row and gauge["drive"] == name
           and lead["proof"]["same_solid"] and lead["proof"]["readback"] and not lead["issues"],
           "incomplete feed evidence for pin trial")
    payload = dict(source_sha256=digest, steps=trial["steps"], dimensions=lead["dimensions"],
                   native=lead["native"], selected=dwell["selected"], issues=data["issues"],
                   production_release=False)
    return dict(payload, plan_sha256=sha256(_encoded(payload)).hexdigest())


def _validate(queue, change_id, rehearse):
    payload = {k: v for k, v in queue.items() if k != "plan_sha256"}
    _check(sha256(_encoded(payload)).hexdigest() == queue.get("plan_sha256"), "pin plan digest mismatch")
    part = payload["native"]["part"]
    native = compile_lead_pin(**queue["dimensions"], part_no=part["part_no"], material=part["material"],
                              material_density_kg_m3=part["material_density_kg_m3"])
    expected = [dict(spec=native["part"], expect=dict(volume_mm3=native["volume_mm3"], volume_tol_mm3=.001)),
                dict(spec=native["drawing"], expect=dict(pdf_pages=1))]
    request = CheckedBuild(change_id=change_id, steps=expected, dry_run=False, rehearse=rehearse)
    _check(_encoded(native) == _encoded(queue["native"])
           and request.steps == CheckedBuild(change_id=change_id, steps=queue["steps"]).steps,
           "changed pin operations or trial steps")
    return request


def _part(adapter, spec, result, queue):
    from ..learn.lead_pin import make_lead_pin
    from ..learn.step_change import _difference
    from ..learn.step_leaf import _measure

    dims = queue["dimensions"]
    r = dims["diameter_mm"]/2
    tapers = result["measured"].get("shaft_end_tapers") or {}
    _check(set(tapers) == {"start", "end"} and all(
        abs(t["length_mm"]-dims["lead_mm"]) <= .001
        and abs(t["end_diameter_mm"]-dims["tip_diameter_mm"]) <= .002 for t in tapers.values()),
        "missing or mismatched pin tapers")

    def verify(raw):
        bodies = []
        _measure(1, raw, _capture=bodies, max_count=1)
        body, = bodies
        diff = _difference(make_lead_pin(**dims), body)
        return dict(same_solid=diff["same_solid"], solid_count=1, sha256=sha256(raw).hexdigest())

    return sw_trial_pair.saved_solid(adapter, result, "pin", [-r, r, -r, r, 0., dims["length_mm"]], verify)


def _drawing(drawing, master, result, native):
    from ..lead_pin_print import verify_lead_pin_print

    pdf = drawing.file.with_suffix(".pdf")
    inspection = result.get("drawing_pdf_inspection") or {}
    _check(drawing.spec == DrawingSpec.model_validate(native["drawing"])
           and master.spec.model_dump(mode="json") == native["part"]
           and list(drawing.resolved.notes) == list(native["drawing_preflight"]["notes"])
           and not (drawing.extra.get("rendered") or {}).get("operation_failures"),
           "changed lead pin drawing plan")
    _check(Path(result.get("drawing_pdf") or "") == pdf == Path(inspection.get("file") or "")
           and not pdf.is_symlink() and pdf.is_file() and 0 < pdf.stat().st_size <= 32 << 20,
           "missing pin trial PDF")
    try:
        checked = verify_lead_pin_print(pdf.read_bytes(), native)
    except ValueError as exc:
        raise CadError(CHECKS_NOT_PASSED, "pin drawing print check failed: "+str(exc)[:180]) from exc
    _check(checked["passed"] and checked["sha256"] == inspection.get("sha256") == _sha256(pdf)
           and len(checked["dimension_checks"]) == 11, "changed or incomplete pin trial PDF")
    return dict(pin_print_verified=True, pdf_sha256=checked["sha256"], print_checks=checked,
                native_parameter_links=False, production_release=False)


def build(service, file, digest, plan_sha256, change_id, pid, rehearse):
    from .clevis_design import _request, _run

    receipt = {}

    def prepare():
        _, data, _, _ = _run(service, file, digest, lambda name, raw: None)
        queue = queue_for(data, digest)
        _check(queue is not None and queue["plan_sha256"] == plan_sha256, "pin plan changed or withheld")
        receipt["native"] = queue["native"]
        return queue

    def inspect(adapter, drawing, master, result):
        evidence = _drawing(drawing, master, result, receipt["native"])
        receipt["pdf"] = drawing.file.with_suffix(".pdf"), evidence["pdf_sha256"]
        return evidence

    def verify():
        _request(service.policy, file, digest)
        if "pdf" in receipt:
            path, expected = receipt["pdf"]
            _check(not path.is_symlink() and path.is_file() and _sha256(path) == expected, "pin PDF changed")

    result = sw_trial_pair.build(service, change_id, pid, rehearse, prepare, verify, validate=_validate,
                                 inspect_part=_part, inspect_drawing=inspect, key="lead_pin_review")
    return dict(result, status="hold", single_pin_only=True, installation_verified=False)
