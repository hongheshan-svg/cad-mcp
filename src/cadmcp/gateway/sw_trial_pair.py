"""Run one measured part and its saved review drawing on a pinned host."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CHECKS_NOT_PASSED
from .checked_build import build_checked
from .drive_project import _host, _printed, _verify_saved_pairs
from .station_input import _check


def saved_solid(adapter, result, label, expected, verify):
    """Read only an unchanged measured native file, then compare the complete solid."""
    actual = result["measured"]
    bounds = actual.get("bbox_bounds_mm", [])
    _check(len(bounds) == 6 and all(abs(a-b) <= .001 for a, b in zip(
        bounds, expected)), f"incorrect saved {label} extents")
    _check(not actual.get("override_mass"), f"{label} mass override")
    path = Path(result["file"])
    with TemporaryDirectory(dir=path.parent, prefix=f".{label}-verify-") as folder:
        step = Path(folder)/"saved.step"
        _check(adapter.export(path, "step", step) == step and not step.is_symlink() and step.is_file()
               and step.stat().st_size <= 8 << 20 and not path.is_symlink()
               and actual["saved_part_sha256"] == _sha256(path), f"{label} changed on STEP readback")
        try:
            proof = verify(step.read_bytes())
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"saved SW {label} does not match the complete trial solid") from exc
    _check(proof["same_solid"] and proof["solid_count"] == 1, f"saved {label} solid mismatch")
    return dict(saved_bounds_mm=bounds, saved_part_sha256=actual["saved_part_sha256"],
                saved_step_sha256=proof["sha256"], complete_solid_verified=True)


def build(service, change_id, pid, rehearse, prepare, verify, *, validate, inspect_part, inspect_drawing, key):
    from ..adapters.solidworks.adapter import saved_part_measurements

    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    with target.lock:
        _check(session is service._session() and session.id == change_id and not session.committed
               and target.adapter is adapter, "expected the registered open change")
        host = _host(adapter, pid)
        queue = prepare()
        request = validate(queue, change_id, rehearse)
        evidence = {}

        def check_host():
            _check(session is service._session() and target.adapter is adapter and _host(adapter, pid) == host,
                   "trial pair host changed")

        def inspect(spec, result, row):
            check_host()
            if spec.kind == "part":
                _printed(spec, result, row)
                evidence.update(inspect_part(adapter, spec, result, queue))
            else:
                models = service.models[session.id]
                row[key] = inspect_drawing(adapter, models[spec.name], models[spec.model], result)
                evidence.update(row[key])
            check_host()

        def confirm():
            check_host()
            drawing_ok = ("saved_section_line" in evidence if key != "lead_pin_review" else
                          evidence.get("pin_print_verified") is True and evidence.get("complete_solid_verified") is True)
            _check("saved_bounds_mm" in evidence and drawing_ok,
                   "incomplete trial pair review")
            _check(verify() is not False, "trial pair source changed")
            _verify_saved_pairs(service, session, adapter, request)
            check_host()

        _check(verify() is not False, "trial pair source changed")
        check_host()
        service.drawing_pool.require_document_headroom(adapter, operation="build")
        with saved_part_measurements(adapter, check_host):
            result = build_checked(service, request, expected_pid=pid, verify_step=inspect, verify_sources=confirm)
        return dict(result, plan_sha256=queue["plan_sha256"], **{key: evidence},
                    strength_verified=False, seating_verified=False, production_release=False,
                    purchase_authorized=False, motion_authorized=False, assembly_release=False)
