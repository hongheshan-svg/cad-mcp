"""Keep heavy geometry and SW replay evidence local. Return only actionable exceptions."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..changeset import _sha256
from ..clevis_design import ClevisDesign
from ..clevis_native import clevis_spec, compile_clevis
from ..errors import CadError, CAPABILITY_UNSUPPORTED, SPEC_INVALID
from .pitch_design import _encoded, _inputs
from .station_input import _bytes, _check
from .thread_review import _source_path
from .trunnion import _unique


def _request(policy, file, digest):
    payload = _bytes(_source_path(policy, file, (".json",)), 2 << 20, digest)
    spec = ClevisDesign.model_validate(json.loads(payload, object_pairs_hook=_unique))
    return spec, _inputs(policy, spec.pitch.file, spec.pitch.sha256)


def _brief(data, plan):
    row, = data["mechanism"]["rows"]
    access = data["pin_access"]
    issues = list(data["issues"])
    warnings = sorted({f["rule"] for checks in (plan["checks"], plan["drawing_preflight"]["checks"])
                       for f in checks["findings"] if f["severity"] == "warning"})
    obstacles = []
    if access:
        obstacles = sorted({v["member"] for p in access["paths"] for v in p["pin_blocked"]+p["extra_blocked"]})
    if "access" in row and not row["access"]["at_neutral_clear"]:
        issues.append("neutral_bolt_access_blocked")
    d = data["dimensions_mm"]
    tooling = data.get("tooling") or {}
    selected = [tooling["routes"][i] for i in tooling.get("screened_indices", [])]
    return dict(status="hold", issues=issues, warnings=warnings, pin_obstacles=obstacles,
                transverse_candidates=access.get("transverse_candidates", []) if access else [],
                screened_tools=sorted({v["tool"] for v in selected}), installation_verified=False,
                stock_mm=[d["length_mm"], d["width_mm"]], row_y_mm=row["row_y_mm"],
                wall_mm=round(data["walls"]["remaining_mm"], 6),
                sampled_poses=len(row.get("motion", {}).get("samples", [])),
                rod_step=row.get("file"), drawing=plan["drawing_preflight"]["status"],
                native_executed=False, continuous_assembly_clearance_verified=False,
                strength_verified=False, thread_verified=False, production_release=False)


def _run(service, file, digest, emit):
    from .clevis_trial import queue_for

    try:
        from ..learn.clevis_design import review

        spec, inputs = _request(service.policy, file, digest)
        data = review(spec, *inputs, emit)
        if (lead := data.get("pin_lead")) and lead["eligible"]:
            from ..lead_pin_native import compile_lead_pin

            pin = compile_lead_pin(**lead["dimensions"], part_no=spec.pin_lead.number,
                                   material=spec.pin_lead.material,
                                   material_density_kg_m3=spec.finger_search.transport.pin_density_kg_m3)
            if not abs(pin["volume_mm3"]-lead["proof"]["volume_mm3"]) < 1e-5:
                raise ValueError("pin volume mismatch between SW plan and STEP")
            lead["native"] = pin
        native = compile_clevis(clevis_spec(**data["dimensions_mm"], part_no=spec.number,
                                           material=spec.material,
                                           material_density_kg_m3=spec.material_density_kg_m3))
        return spec, data, native, queue_for(data, native, digest)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "offline STEP support required") from exc
    except (ValueError, RuntimeError, ArithmeticError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, f"invalid clevis design: {str(exc)[:400]}") from exc


def plan(service, file, digest):
    root = service.policy.workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    destination = root/("clevis-review-"+uuid4().hex)
    with TemporaryDirectory(dir=root, prefix=".clevis-") as folder:
        stage = Path(folder)
        hashes = {}

        def emit(name, content):
            with (stage/name).open("xb") as stream:
                stream.write(content)
            hashes[name] = sha256(content).hexdigest()

        try:
            spec, data, native, queue = _run(service, file, digest, emit)
            summary = _brief(data, native)
            if lead := data.get("pin_lead"):
                summary.update(pin_lead_count=len(lead["rows"]), pin_lead_eligible=len(lead["eligible"]))
                if lead["eligible"]:
                    selected = lead["rows"][lead["eligible"][0]]
                    summary.update(pin_lead_mm=selected["lead_mm"], pin_tip_mm=selected["tip_diameter_mm"],
                                   lead_free_depth_mm=selected["free_depth_mm"], lead_land_mm=selected["min_land_mm"],
                                   pin_trial_available=_pin_steps(data) is not None, transition_verified=False)
            if data.get("finger"):
                from .finger_trial import queue_for

                finger = data["finger"]
                choice = queue_for(data, digest)
                summary.update(finger_count=len(finger["rows"]), finger_eligible=len(finger["eligible"]))
                if finger.get("loading"):
                    summary["finger_empty_windows"] = sum("empty_preload_window" in r["issues"]
                                                          for r in finger["rows"] if r["routes"])
                    summary["finger_routable"] = sum(bool(r["routes"]) for r in finger["rows"])
                if drive := finger.get("drive"):
                    first = (drive["eligible"] or drive["finger_indices"])[0]
                    study = drive["rows"][str(first)]
                    summary.update(finger_only_count=len(drive["finger_indices"]), drive_example_row=first,
                                   drive_candidates=study["candidates"],
                                   center_reserve_mm=study["requirements"]["center_reserve_mm"],
                                   tilted_reserve_mm=study["requirements"]["tilted_reserve_mm"],
                                   tilt_below_deg=study["requirements"]["tilt_below_deg"],
                                   fixed_stop_possible=study["requirements"]["fixed_stop_possible"])
                if entry := finger.get("entry"):
                    first = (finger["eligible"] or drive["eligible"])[0]
                    summary.update(entry_example_row=first, entry_rows=len(finger["eligible"]),
                                   entry_issues=sorted({reason for case in entry["rows"][str(first)].values()
                                                        for reason in case["issues"]}),
                                   entry_candidates=entry["accepted"].get(str(first), []))
                if dwell := finger.get("transition"):
                    from .lead_pin_trial import queue_for as pin_queue

                    if candidate := pin_queue(data, digest):
                        summary.update(pin_plan_sha256=candidate["plan_sha256"], pin_trial_tool="cad_build_lead_pin_trial")
                    case = _dwell_case(dwell)
                    summary.update(dwell_screened=dwell["screened"], dwell_issues=case["issues"],
                                   dwell_required_mm=case["travel_required_mm"],
                                   dwell_tip_limit_mm=case["travel_only_tip_limit_mm"],
                                   dwell_travel_reserve_mm=case["travel_reserve_mm"],
                                   dwell_gap_mm=case["throat"]["measured_gap_mm"])
                if choice:
                    summary.update(finger_plan_sha256=choice["plan_sha256"],
                                   finger_trial_tool="cad_build_jaw_finger_trial", finger=finger["dimensions"])
            if queue is not None:
                summary.update(plan_sha256=queue["plan_sha256"], trial_tool="cad_build_clevis_trial")
            data.update(native=native, request=spec.model_dump(mode="json"), source_sha256=digest)
            emit("review.json", _encoded(data))
            emit("manifest.json", _encoded(dict(summary=summary, files=hashes, source_sha256=digest)))
            _request(service.policy, file, digest)
        except (ValueError, RuntimeError, ArithmeticError, RecursionError) as exc:
            raise CadError(SPEC_INVALID, f"invalid clevis report: {str(exc)[:400]}") from exc
        _check({f.name for f in stage.iterdir()} == hashes.keys()
               and all(not (stage/k).is_symlink() and (stage/k).is_file() and _sha256(stage/k) == v
                       for k, v in hashes.items()), "clevis review files changed before publication")
        stage.rename(destination)
        return dict(summary, file=str(destination/"review.json"), sha256=hashes["review.json"])


def _dwell_case(dwell):
    if not dwell["selected"]:
        return dwell["results"][0]
    i, name, _ = dwell["selected"]
    return next(r for r in dwell["results"] if r["row"] == i and r["drive"] == name)


def _pin_steps(data):
    lead = data.get("pin_lead") or {}
    finger = data.get("finger") or {}
    if not lead.get("native") or not finger.get("entry") or not finger["eligible"]:
        return None
    from .checked_build import CheckedStep

    pin = lead["native"]
    steps = [CheckedStep(spec=pin["part"], expect=dict(volume_mm3=pin["volume_mm3"], volume_tol_mm3=.001)),
             CheckedStep(spec=pin["drawing"], expect=dict(pdf_pages=1))]
    return dict(steps=[step.model_dump(mode="json", exclude_unset=True) for step in steps],
                dry_run=True, native_executed=False, production_release=False,
                assembly_issues=data["issues"], transition_verified=False)


def detail(service, file, digest, section):
    path = _source_path(service.policy, file, (".json",))
    _check(path.name == "review.json" and path.parent.name.startswith("clevis-review-")
           and path.parent.parent == service.policy.workspace_root.resolve(), "expected a clevis review")
    try:
        data = json.loads(_bytes(path, 16 << 20, digest), object_pairs_hook=_unique)
        if section == "drawing":
            value = data["native"]["drawing_preflight"]
        elif section == "motion":
            row, = data["mechanism"]["rows"]
            value = dict(issues=row["issues"], seat=row.get("seat_clearance"),
                         samples=row.get("motion", {}).get("samples", []))
        elif section == "pin_transition":
            dwell = (data.get("finger") or {}).get("transition")
            value = None
            if dwell:
                value = {k: v for k, v in dwell.items() if k != "results"}
                value.update(count=len(dwell["results"]), example=_dwell_case(dwell))
        elif section == "pin_trial":
            value = _pin_steps(data)
        elif section == "pin_lead":
            lead = data.get("pin_lead")
            value = None
            if lead:
                value = {k: v for k, v in lead.items() if k not in ("rows", "native", "proof", "eligible", "change")}
                value.update(count=len(lead["rows"]), screened=len(lead["eligible"]),
                             rejection_counts={issue: sum(issue in r["issues"] for r in lead["rows"])
                                               for issue in sorted({i for r in lead["rows"] for i in r["issues"]})})
                if lead["eligible"]:
                    value.update(selected=lead["rows"][lead["eligible"][0]], volume_mm3=lead["proof"]["volume_mm3"],
                                 removed_mm3=lead["change"]["removed"]["volume_mm3"],
                                 drawing_preflight_passed=lead["native"]["drawing_preflight"]["checks"]["passed"],
                                 pin_trial_available=_pin_steps(data) is not None, native_executed=False)
        elif section == "pin_entry":
            finger = data.get("finger") or {}
            entry = finger.get("entry")
            value = None
            if entry:
                first = (finger["eligible"] or finger["drive"]["eligible"])[0]
                value = {k: v for k, v in entry.items() if k not in ("rows", "accepted", "accepted_before_dwell")}
                if "accepted_before_dwell" in entry:
                    value["before_dwell"] = entry["accepted_before_dwell"].get(str(first), [])
                value.update(example_row=first, candidates=entry["accepted"].get(str(first), []),
                             checks=entry["rows"][str(first)])
        elif section == "pin_drive":
            drive = (data.get("finger") or {}).get("drive")
            value = None
            if drive:
                first = (drive["eligible"] or drive["finger_indices"])[0]
                value = {k: v for k, v in drive.items() if k != "rows"}
                value.update(example_row=first, **drive["rows"][str(first)])
        elif section == "finger":
            finger = data.get("finger")
            value = None
            if finger:
                value = {k: v for k, v in finger.items() if k not in ("native", "proof", "rows", "drive", "entry", "transition")}
                value["rows"] = [dict(root_mm=r["root_mm"], transition_mm=r["transition_mm"],
                                      pair_cost=r["pair_cost"], tip_mm=round(r["loads"]["tip_mm"], 6),
                                      preload_above_n=r["loads"]["preload_above_n"],
                                      preload_below_n=r["loads"]["preload_below_n"],
                                      routes=r["routes"], issues=r["issues"]) for r in finger["rows"]]
                if finger["eligible"]:
                    value["illustrated_choice"] = finger["rows"][finger["eligible"][0]]
        elif section in ("retention", "tooling"):
            value = data.get(section)
        elif section in ("walls", "fit", "pin_access", "change"):
            value = data[section]
        else:
            raise ValueError("unknown section")
        _check(len(_encoded(value)) <= 32768, "inspect oversized evidence locally")
        return dict(section=section, evidence=value, status="hold", production_release=False)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, "invalid clevis review") from exc
