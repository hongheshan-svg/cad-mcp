"""Recompute a compact sleeve proposal before each checked trial."""
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from ..errors import CadError, SPEC_INVALID
from ..sleeve_design import SleeveRequest, plan
from ..sleeve_native import prepare_sleeve
from .checked_build import CheckedBuild, build_checked
from .station_input import _bytes, _check, _encoded, _unique
from .thread_review import _source_path


def _host(adapter, pid):
    from ..adapters.solidworks.memory import cad_processes
    from ..adapters.solidworks.parallel import _desktop_lock_state
    from ..versioning import sw_version_from_revision

    _check(adapter.cad == "solidworks" and adapter.version == "2024" and adapter.sw is not None
           and pid > 0 and cad_processes() == {pid: "sldworks.exe"}
           and _desktop_lock_state(pid) == "unlocked", "expected a single unlocked, connected SW 2024 host")
    identity = adapter.project_host_identity()
    _check(identity["pid"] == pid and sw_version_from_revision(identity["revision"]) == "2024",
           "native host or revision mismatch")
    return identity


def _prepare(service, file, digest):
    def inputs():
        raw = _bytes(_source_path(service.policy, file, (".json",)), 1 << 20, digest)
        request = SleeveRequest.model_validate(json.loads(raw, object_pairs_hook=_unique))
        data = None
        if request.source:
            ref = request.source.step
            data = _bytes(_source_path(service.policy, ref.file, (".step", ".stp")), 64 << 20, ref.sha256)
        return request, data

    try:
        req, data = inputs()
        source = None
        if req.source:
            from ..learn.round_sleeve import inspect_sleeve

            source = inspect_sleeve(data, req.source.step.sha256, req.source.solid_index)
        evidence = plan(req, source)
        target = evidence["target"]
        brief = {k: evidence[k] for k in ("mode", "holds", "production_release", "purchase_authorized",
                                           "strength_verified")}
        brief.update(input_sha256=digest, native_executed=False, trial_available=False, plan_sha256=None,
                     fit_checked=bool(req.fit), target=None)
        if "before" in evidence:
            brief["source_problems"] = evidence["before"]["problems"]
        if "batch" in evidence:
            selection = evidence["batch"]["review"]
            brief["stock"] = {k: selection[k] for k in ("status", "preferred")}
        steps = []
        if target:
            dims = {k: target[k] for k in ("outer_mm", "inner_mm", "length_mm")}
            notes = ()
            if fit := req.fit:
                notes = (f"试算半宽(mm) 内径±{fit.bore_pm} 外径±{fit.outside_pm} 长度±{fit.length_pm}",
                         f"试算偏心上限{fit.axis_offset_max} mm，要求最小壁厚{fit.min_wall} mm。")
            prepared = prepare_sleeve(name=req.name, number=req.number, title=req.title, material=req.material,
                                      material_density_kg_m3=req.material_density_kg_m3, review_notes=notes, **dims)
            steps = prepared.pop("steps")
            steps[0]["expect"] = dict(volume_mm3=prepared["volume_mm3"], volume_tol_mm3=.0001,
                                      bbox_mm=[dims["outer_mm"]]*2+[dims["length_mm"]], bbox_tol_mm=.0001)
            steps[1]["expect"] = dict(pdf_pages=1)
            stamp = hashlib.sha256(_encoded(dict(input_sha256=digest, steps=steps))).hexdigest()
            brief.update(target=dims, trial_available=True, plan_sha256=stamp,
                         warning_rules=sorted({item["rule"] for item in prepared["warnings"]}))
            evidence["preflight"] = {k: v for k, v in prepared.items() if k not in ("part", "drawing")}
        return brief, evidence, steps, inputs
    except (ValueError, TypeError, ArithmeticError, RuntimeError, OSError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def review(service, file, digest, section="summary"):
    brief, evidence, steps, _ = _prepare(service, file, digest)
    if section == "summary":
        return brief
    if section == "steps":
        return dict(brief, steps=steps)
    if section == "evidence":
        return dict(brief, evidence=evidence)
    raise CadError(SPEC_INVALID, "unknown sleeve review section")


def _saved_print(native, inspection, part, expected):
    _check(inspection.get("page_count") == 1 and
           inspection.get("design_signature", {}).get("status") == "verified", "unverified drawing signature")
    _check(native.get("section") and native.get("dangling") == 0 and not native.get("dangling_annotations")
           and not native.get("unresolved_references") and {Path(p) for p in native["references"]} == {part},
           "unverified sleeve section or source")
    measured = {d["ref"]: d["value_mm"] for d in native["dimensions"] if d.get("associative") is True}
    _check(len(native["dimensions"]) == 3 and measured.keys() == expected.keys()
           and all(abs(measured[k]-v) <= .00001 for k, v in expected.items()), "wrong sleeve dimensions")
    return measured


def _saved_part(data, target):
    from ..learn.round_sleeve import _inspect
    from ..learn.step_pair import _read

    actual = _inspect(_read(data))
    _check(math.dist(actual["origin_mm"], [0, 0, 0]) <= .00001
           and math.dist(actual["direction"], [0, 0, 1]) <= 1e-7
           and all(abs(actual[k]-v) <= .00001 for k, v in target.items()), "wrong saved sleeve")
    return actual


def build(service, file, digest, plan_sha256, change_id, pid=None, dry_run=True, rehearse=False):
    brief, evidence, steps, verify_inputs = _prepare(service, file, digest)
    _check(steps and plan_sha256 == brief["plan_sha256"], "sleeve trial withheld or plan changed")
    request = CheckedBuild(change_id=change_id, steps=steps, dry_run=dry_run, rehearse=rehearse)
    if request.dry_run:
        return dict(build_checked(service, request), proposal=brief)
    session = service._session()
    target = service._target(session.target_id)
    with target.lock:
        adapter = target.adapter
        _check(type(pid) is int and pid > 0 and getattr(adapter, "sw", None) is not None,
               "expected an attached SW 2024 instance and PID")
        service.drawing_pool.require_document_headroom(adapter, operation="sleeve trial")
        host = _host(adapter, pid)
        part = None

        def verify(spec, result, row):
            nonlocal part
            path = Path(result["file"])
            service.drawing_pool.require_document_headroom(adapter)
            if spec.kind == "part":
                part = path
                adapter.require_cold_external_references({part})
                with TemporaryDirectory(dir=session.out) as tmp:
                    out = Path(tmp) / "sleeve.step"
                    adapter.export(part, "step", out)
                    row["sleeve_geometry"] = _saved_part(out.read_bytes(), brief["target"])
            else:
                native = adapter.read_cold_native(path, {part})
                expected = evidence["preflight"]["drawing_preflight"]["dimensions_mm"]
                row["saved_dimensions_mm"] = _saved_print(native, result["drawing_pdf_inspection"], part, expected)

        def recheck():
            verify_inputs()
            _check(target.adapter is adapter and _host(adapter, pid) == host, "sleeve host changed")

        return dict(build_checked(service, request, expected_pid=pid, verify_step=verify, verify_sources=recheck),
                    plan_sha256=plan_sha256, purchase_authorized=False)
