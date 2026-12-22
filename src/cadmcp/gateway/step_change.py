"""Bind common-frame STEP revisions to authorized inputs and saved CAD output."""
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from ..learn.step_shoulders import _LIMIT
from .station_input import _bytes, _check
from .thread_review import _source_path


def _load(policy, ref):
    return _bytes(_source_path(policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256)


def plan_tube_shift(policy, request):
    data = _load(policy, request.tube.source)
    scene = _load(policy, request.installed.assembly.scene) if request.installed else None
    try:
        from ..learn.tube_shift import plan

        return dict(ok=True, **plan(request, data, scene))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def rebuild_tube_member(policy, request):
    data = _load(policy, request.source)
    try:
        from ..learn.tube_member import rebuild

        return dict(ok=True, **rebuild(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_axial_restraint(policy, request):
    data = _load(policy, request.assembly.scene)
    try:
        from ..learn.axial_restraint import inspect

        return dict(ok=True, **inspect(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def compare_assembly(policy, request):
    before, after = (_load(policy, item.scene) for item in (request.before, request.after))
    try:
        from ..learn.assembly_change import compare

        return dict(ok=True, **compare(request, before, after))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_panel_insert(policy, request):
    data = _load(policy, request.scene)
    try:
        from ..learn.panel_insert import inspect

        return dict(ok=True, **inspect(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def fit_end_clearance(policy, request):
    data = _load(policy, request.scene)
    try:
        from ..learn.end_clearance import fit

        return dict(ok=True, **fit(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def read_sw_part_bounds(policy, request):
    ref = request.source
    data = _bytes(_source_path(policy, ref.file, (".sldprt",)), 128 << 20, ref.sha256)
    try:
        from ..learn.sw_saved_bounds import saved_part_bounds

        evidence = saved_part_bounds(data, configuration=request.configuration, expected_sha256=ref.sha256,
                                     transform_mm=[*request.world_from_part, (0., 0., 0., 1.)])
        return dict(ok=True, **evidence)
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_pivot_withdrawal(policy, request):
    ctx = request.context
    sources = [_load(policy, ref) for ref in (ctx.host, ctx.original, ctx.motion.scene)]
    try:
        from ..learn.pivot_withdrawal import check

        return dict(ok=True, **check(request, *sources))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_pivot_context(policy, request):
    sources = [_load(policy, ref) for ref in (request.host, request.original, request.motion.scene)]
    try:
        from ..learn.pivot_context import check

        return dict(ok=True, **check(request, *sources))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_pivot_sweep(policy, request):
    data = _load(policy, request.scene)
    try:
        from ..learn.pivot_sweep import sweep

        return dict(ok=True, **sweep(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def trial_pin_relief(policy, request):
    data = _load(policy, request.scene)
    try:
        from ..learn.pin_relief import relieve

        return dict(ok=True, **relieve(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def balance_pair(policy, request):
    data = _load(policy, request.scene)
    try:
        from ..learn.paired_span import balance

        return dict(ok=True, **balance(request, data))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def review_panel(policy, request):
    data = _load(policy, request.source)
    try:
        from ..learn.return_panel import develop

        return dict(ok=True, **develop(data, request))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _compare(request, before, after, export_expected=False):
    from ..learn.step_change import compare_change

    try:
        return compare_change(request, before, after, export_expected=export_expected)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def review_radial_seat(policy, request):
    import base64
    from ..radial_seat import radial_trial
    from ..step_change import StepChange
    from ..learn.radial_seat import measure_ring

    data = _load(policy, request.original)
    try:
        report = radial_trial(request)
        ring = report["original_ring"] = measure_ring(request, data, 0.)
        if (not ring["supported_mm2"] or
                ring["supported_mm2"] > report["original"]["support"]["flat_area_upper_bound_mm2"]+1e-6):
            report["reasons"].append("flat_registration")
        elif report["change"]:
            try:
                trial = _compare(StepChange(**report["change"]), data, None, True)
            except CadError as exc:
                if exc.code != SPEC_INVALID:
                    raise
                report.update(replay_error=exc.message)
                report["reasons"].append("step_replay")
            else:
                raw = base64.b64decode(trial["trial"]["step_base64"], validate=True)
                report["trial_ring"] = measure_ring(request, raw, report["candidate"]["depth_mm"])
                if not report["trial_ring"]["full_area"]:
                    report["reasons"].append("missing_support")
                else:
                    report.update(replay=trial["replay"], trial=trial["trial"])
        elif not ring["full_area"]:
            report["reasons"].append("missing_support")
        if report["reasons"]:
            report["status"] = "hold"
        return dict(ok=True, **report)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def compare_files(policy, request, revised, export_expected):
    if revised is None:
        if not export_expected or not (request.resizes or request.edits):
            raise CadError(SPEC_INVALID, "provide a revised file or request a changed trial export")
        return dict(ok=True, **_compare(request, _load(policy, request.original), None, True))
    return dict(ok=True, **_compare(request, _load(policy, request.original),
                                   _load(policy, revised), export_expected))


def preflight(policy, adapter, request):
    from ..learn.step_change import _read, _replay

    if not callable(getattr(adapter, "export_contact_step", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot re-export an idle saved configuration")
    try:
        _, history = _replay(_read(_load(policy, request.original)), request.edits, request.resizes)
        return dict(original_sha256=request.original.sha256, configuration=request.configuration,
                    replay=history, status="pending_native_export")
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def check_saved(svc, session, adapter, pid, request, path, measured):
    digest = _sha256(path)
    svc.drawing_pool.require_document_headroom(adapter)
    adapter.require_idle_readback()
    with TemporaryDirectory(dir=session.root, prefix=".step-revision-") as tmp:
        dest = Path(tmp)/"revised.step"
        adapter.export_contact_step(path, request.configuration, dest)
        adapter.require_idle_readback()
        adapter.release_project_references(pid)
        shape = _bytes(dest, _LIMIT, _sha256(dest))
    report = _compare(request, _load(svc.policy, request.original), shape)
    _check(_sha256(path) == digest, "native file changed while measuring the revision")
    return measured_report(request, report, digest, measured)


def measured_report(request, report, digest, measured):
    # Cross-check the saved export against the native build before accepting the geometry.
    lo, hi = report["after"]["bounds_mm"]
    spans = [b-a for a, b in zip(lo, hi, strict=True)]
    def agrees(value, expected):
        return (type(value) in (int, float) and value > 0
                and math.isclose(value, expected, rel_tol=1e-6, abs_tol=.02))

    issues = report["issues"].copy()
    bbox = measured.get("bbox_mm")
    if measured.get("source") != "cad":
        issues.append("missing_native_measurement")
    if not agrees(measured.get("volume_mm3"), report["after"]["volume_mm3"]):
        issues.append("native_volume_mismatch")
    if (not isinstance(bbox, (list, tuple)) or len(bbox) != 3
            or not all(agrees(a, b) for a, b in zip(bbox, spans, strict=True))):
        issues.append("native_bbox_mismatch")
    # Keep large batches compact. Retain mismatch locations on the first failure.
    result = dict(status="mismatch" if issues else "matched", native_sha256=digest,
                  configuration=request.configuration, issues=issues, exported_bbox_mm=spans,
                  exported_volume_mm3=report["after"]["volume_mm3"],
                  original_sha256=report["original_sha256"], revised_sha256=report["revised_sha256"],
                  added_mm3=report["change"]["added"]["volume_mm3"],
                  removed_mm3=report["change"]["removed"]["volume_mm3"])
    if request.resizes:
        result.update(change_reference=report["change_reference"], resize_delta_mm3=report["resize_delta_mm3"],
                      total_volume_delta_mm3=report["total_volume_delta_mm3"], requires_new_part_review=True)
    if issues:
        result.update(residual=report["residual"], bore_walls=report["bore_walls"])
    return result
