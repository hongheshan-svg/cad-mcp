"""Recheck a backed joint against saved trial plates and optional pins without starting CAD.

Supply the SHA-256 recorded for the completed run's result.json. With --offline,
pass the preflight JSON and --uses instead. That mode builds temporary nominal
plates and never reports a saved SolidWorks pair.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pydantic import TypeAdapter

from cadmcp.backed_fastening import BackedJoint
from cadmcp.changeset import _sha256
from cadmcp.drawing_scope import spec_digest
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.gateway.station_input import _bytes, _check
from cadmcp.gateway.step_change import _load
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _common, _mounted, _read
from cadmcp.learn.step_scene import _enclosing_box, _near
from cadmcp.learn.step_shoulders import _LIMIT
from cadmcp.policy import Policy
from cadmcp.trial_project import TrialUse, plan_trials

if __package__:
    from . import sw2024_trial_project as trial
else:
    import sw2024_trial_project as trial


def _file(path):
    return trial.single._local_file(path.absolute())


def _idle(record, host):
    _check(record["idle"] is True and record["host"] == host and record["documents"] == 0
           and record["command_in_progress"] is False, "trial desktop did not stay idle on the recorded host")


def _saved_run(root, result, plan):
    """Check the existing cold-export ledger and project review, with no desktop access."""
    host = result["expected_host"]
    trial.single.check_recorded_host(host)
    _check(root.parent == trial.WORKSPACE and str(root) == result["directory"]
           and result["queue_attempted"] is True, "unexpected trial run directory or queue state")
    for stage in ("before", "admission", "after"):
        _idle(result[stage], host)
    queue = json.loads(_file(root / "queue.json").read_bytes())
    validation = json.loads(_file(root / "validate.json").read_bytes())
    _check(queue["ok"] is True and validation["ok"] is True, "failed project queue or validation")
    session = root / "ws" / queue["change_id"]
    review = Path(queue["review"]["evidence"])
    _check(session.parent == root / "ws" and session.resolve(strict=True) == session
           and Path(queue["progress"]).parent == session
           and review.parent.parent == session / "out" and review.name == "review.json",
           "redirected queue progress or review evidence")
    admission = json.loads(_file(root / "admission.json").read_bytes())
    _check(admission["host"] == host and admission["state"] == result["admission"]
           and admission["change_id"] == queue["change_id"] and admission["files"] == result["files"]
           and admission["uses_sha256"] == result["uses_sha256"] and admission["node_sha256"] == result["node_sha256"]
           and json.loads(_file(root / "after.json").read_bytes()) == result["after"],
           "admission and completion evidence are not from this run")
    work = session / "work"
    models = {}
    for job in plan["jobs"]:
        for spec in (job["part"], job["drawing"]):
            name = spec["name"]
            models[name] = SimpleNamespace(spec=SimpleNamespace(model=job["part"]["name"]),
                                           file=work / result["files"][name])
    snapshot = SimpleNamespace(_session=lambda: SimpleNamespace(id=session.name, root=session, work=work),
                               _models=lambda: models)
    verified = trial._verify(snapshot, host, plan["project"], result["files"], queue, validation)
    _check(verified == result["verified"], "native files or drawing review differ from the trial result")
    return work


def _saved_part(root, work, result, name, row):
    _check(row["status"] == "verified" and row["verified"] is True and row["configuration"].strip()
           and row["difference"]["same_solid"] is True,
           f"{name}: missing verified cold export")
    for stage in ("before", "after"):
        _idle(row[stage], result["expected_host"])
    folder = root / "step"
    _check(json.loads(_file(folder / (name + ".receipt.json")).read_bytes()) == row,
           f"{name}: cold export receipt changed")
    native = work / result["files"][name]
    _check(str(native) == row["native_file"] and result["verified"]["native_sha256"][str(native)] == row["native_sha256"]
           and _sha256(_file(native)) == row["native_sha256"], f"{name}: saved model changed")
    with native.open("rb") as stream:
        _check(stream.read(8) == bytes.fromhex("d0cf11e0a1b11ae1"), f"{name}: expected compound SolidWorks document")
    for kind in ("saved", "nominal"):
        path = folder / f"{name}.{kind}.step"
        _check(str(path) == row[kind + "_file"] and _sha256(_file(path)) == row[kind + "_sha256"],
               f"{name}: {kind} STEP changed")
    return Path(row["saved_file"])


def _saved_plate(root, work, result, name, row):
    _check(row["assembly_reference"]["verified"] is True
           and row["assembly_reference"]["saved_difference"]["same_solid"] is True,
           f"{name}: missing verified assembly reference")
    return _saved_part(root, work, result, name, row)


def _candidate(role, job, row, work, result, folder):
    part = resolve_part(PartSpec.model_validate(job["part"]))
    nominal = trial._nominal_step(part)
    _check(nominal["scope"] == row["scope"], f"{role}: wrong trial geometry type")
    data = base64.b64decode(nominal["step_base64"], validate=True)
    expected = _read(data)
    if work:
        path = (_saved_part if role == "pin" else _saved_plate)(folder, work, result, part.name, row)
        registered = PartSpec.model_validate_json(_file(work / (part.name + ".spec.json")).read_bytes())
        _check(registered == PartSpec.model_validate(job["part"]), f"{role}: saved part specification changed")
        sha = row["saved_sha256"]
    else:
        _check(row["status"] == "planned" and row["verified"] is False
               and (role == "pin" or row["assembly_reference"]["verified"] is False), f"{role}: expected an offline plan")
        path = folder / (part.name + ".nominal.step")
        with path.open("xb") as stream:
            stream.write(data)
        sha = nominal["sha256"]
    saved = _read(_bytes(_file(path), _LIMIT, sha))
    _check(_difference(expected, saved)["same_solid"], f"{role}: part no longer matches its design")
    if nominal["scope"] == "recessed_plate" and any(h.cbore for h in part.holes):
        _verify_bore_spans(saved, part.thickness, nominal, row, work)
    return saved, dict(file=str(path), sha256=sha)


def _verify_bore_spans(saved, thickness, nominal, row, work):
    """A through wall and the larger counterbore wall must meet on the specified side."""
    from cadmcp.learn.recessed_plate import _measure

    expected = [[*h["center_mm"], h["diameter_mm"], *h["span_mm"]] for h in nominal["holes"]]
    _check("nominal_bore_spans_mm" in row, "missing counterbore spans in the trial record")
    recorded = [[*b, *z] for b, z in zip(row["nominal_bores"], row["nominal_bore_spans_mm"], strict=True)]
    _compare(recorded, expected, "counterbore spans")
    _, measured, _ = _measure(saved, dict(slots=nominal["slots"], bores=expected), thickness, allow_split=True)
    if work:
        _compare(row["saved_bores"], measured, "saved counterbore spans")


def _replace(role, pair, joint, result, plan, references, policy, work, folder):
    original = getattr(joint, role)
    if role == "clamped":
        registration = trial.CounterboreSource.model_validate_json(pair.read_bytes())
        number = registration.part_no
        _check(original == registration.source, "clamped: expected the original joint STEP and pose")
    else:
        report = json.loads(pair[1].read_bytes())
        number = report["jobs"][0]["part"]["part_no"]
    _check(number in references and (role != "tapped" or joint.internal.part_no == number),
           f"{role}: wrong or duplicate reference")
    ref = references.pop(number)
    if role == "clamped":
        _check(_sha256(pair) == ref["request_sha256"], "clamped: registration changed")
    else:
        _check(_sha256(pair[1]) == ref["report_sha256"] and _sha256(pair[0]) == ref["request_sha256"]
               and original.part.sha256 == report["revised"]["source_sha256"]
               and original.model_dump(mode="json")["pose"] == ref["trial_to_assembly"],
               f"{role}: joint member or pose differs from the revised trial")
    job, = [j for j in plan["jobs"] if j["part"]["part_no"] == number]
    name = job["part"]["name"]
    row = result["step_checks"][name]
    recorded = row["assembly_reference"]
    _check(row["scope"] == ref.get("scope", "recessed_plate") and row["part_no"] == number
           and all(recorded[k] == v for k, v in ref.items() if k != "verified")
           and recorded["nominal_difference"]["same_solid"] is True,
           f"{role}: stale STEP registration or wrong part")
    saved, file = _candidate(role, job, row, work, result, folder)
    # Only the two recessed references are in trial coordinates. The clamped
    # source may have a different frame and is compared in the assembly below.
    if role != "clamped":
        revision = _read(_load(policy, original.part))
        _check(_difference(revision, saved)["same_solid"], f"{role}: plate no longer matches the revised trial")
    trial._compare_assembly(policy, ref, saved, "replay")
    return dict(part=file, pose=ref["trial_to_assembly"]), dict(
        part_no=number, model=name, original_sha256=original.part.sha256, step_sha256=file["sha256"],
        native_sha256=row.get("native_sha256") if work else None, configuration=row.get("configuration") if work else None,
        pose=ref["trial_to_assembly"], source_sha256=ref["source_sha256"], source_difference=ref["replay_difference"],
        issues=ref.get("issues", []), status=ref["status"])


def _replace_pins(number, joint, result, plan, policy, work, folder):
    """The original joint fixes each instance's pose. Never infer a placement from cylinder symmetry."""
    entries = [r for r in plan["register"] if r["part_no"] == number]
    _check(len(entries) == 1, "pin: expected one registered trial number")
    name, count = entries[0]["model"], entries[0]["quantity"]
    neighbors = joint.model_dump(mode="json")["neighbors"]
    labels = {key for key in neighbors if key.casefold().startswith("pin") and key[3:].isdigit()}
    _check(count == len(labels) and labels == {f"Pin{i}" for i in range(count)},
           "pin: neighbor numbering or quantity differs from the trial register")
    row = result["step_checks"][name]
    _check(row["scope"] in {"trial_pin", "trial_flange_pin"} and row["part_no"] == number, "pin: wrong trial part")
    job, = [j for j in plan["jobs"] if j["part"]["name"] == name]
    saved, file = _candidate("pin", job, row, work, result, folder)
    steps = resolve_part(PartSpec.model_validate(job["part"])).shaft_steps
    length, diameter = steps[0]
    if row["scope"] == "trial_flange_pin":
        from cadmcp.learn.trial_flange_pin import _measure

        thickness, flange = steps[1]
        dimensions = (diameter, length+thickness, flange, thickness)
    else:
        from cadmcp.learn.trial_pin import _measure

        dimensions = (diameter, length)
    measured = _measure(saved, *dimensions)
    for stage in (("nominal", "saved") if work else ("nominal",)):
        for key, value in measured.items():
            _compare(row[stage + "_" + key], value, "pin." + stage + "_" + key)
    instances, mounted = {}, {}
    for label in sorted(labels):
        original = joint.neighbors[label].part
        reference = _read(_load(policy, original))
        _measure(reference, *dimensions)
        diff = _difference(reference, saved)
        _check(diff["same_solid"], f"{label}: pin does not match original neighbor")
        body = _mounted(saved, joint.neighbors[label].pose[:3])
        box = _enclosing_box(body)
        for key, (other, bounds) in mounted.items():
            if _near(box, bounds):
                _check(_common(body, other) == 0, f"{label}: pin overlaps {key} in assembly")
        mounted[label] = body, box
        neighbors[label]["part"] = file
        instances[label] = dict(original_sha256=original.sha256, pose=neighbors[label]["pose"], source_difference=diff)
    return neighbors, dict(part_no=number, model=name, quantity=count, step_sha256=file["sha256"],
                           native_sha256=row.get("native_sha256") if work else None,
                           configuration=row.get("configuration") if work else None,
                           instances=instances, status="hold", **measured)


def _compare(left, right, key):
    """Preserve order and identifiers down to individual sites, drivers and screw poses."""
    if isinstance(left, dict) and isinstance(right, dict):
        _check(left.keys() == right.keys(), f"{key}: different fields")
        for name, value in left.items():
            _compare(value, right[name], key + "." + name)
    elif isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        _check(len(left) == len(right), f"{key}: different counts")
        for i, (a, b) in enumerate(zip(left, right, strict=True)):
            _compare(a, b, f"{key}[{i}]")
    elif type(left) in (int, float) and type(right) in (int, float):
        _check(math.isfinite(left) and math.isfinite(right) and math.isclose(left, right, rel_tol=1e-8, abs_tol=1e-6),
               f"{key}: expected {left}, found {right}")
    else:
        _check(type(left) is type(right) and left == right, f"{key}: changed result")


def _screen(joint, baseline, replacements):
    data = joint.model_dump(mode="json")
    data.update(replacements)
    current = BackedJoint.model_validate(data)
    with trial._quiet_transfer():
        report = server.cad_screen_backed_joint(current)
    _check(report.get("ok") is True and report["input_sha256"] == spec_digest(current.model_dump(mode="json")),
           f"joint screen failed: {report.get('error')}")
    for key in ("sites", "candidates", "registered_neighbors", "unresolved", "status", "scope",
                "evidence", "selection_review", "currency", "basis"):
        _compare(baseline[key], report[key], key)
    _check(bool(report["export"]) == bool(baseline["export"]), "joint trial export eligibility changed")
    if report["export"]:
        for key in ("code", "members", "same_solids", "scope", "threaded_overlap_mode"):
            _compare(baseline["export"][key], report["export"][key], "export." + key)
    return report


def review(args):
    result_path = _file(args.result)
    result = json.loads(_bytes(result_path, _LIMIT, args.result_sha256))
    _check(result["ok"] is True and result["mode"] == ("offline" if args.offline else "apply")
           and result["errors"] == 0 and result["production_release"] is False and result["purchase_authorized"] is False
           and bool(args.uses) == args.offline, "expected completed run, or --offline with --uses and a preflight")
    root = result_path.parent
    if args.offline:
        _check(result["queue_attempted"] is False and result["step_all_verified"] is False, "not a preflight")
    else:
        _check(result_path.name == "result.json" and root.parent == trial.WORKSPACE, "expected original result.json")
    uses_path = _file(args.uses if args.offline else root / "uses.json")
    uses = TypeAdapter(list[TrialUse]).validate_json(_bytes(uses_path, _LIMIT, result["uses_sha256"]))
    plan = plan_trials(result["project"], uses)
    files = {r[key]: r[key] + ext for r in plan["register"] for key, ext in (("model", ".SLDPRT"), ("drawing", ".SLDDRW"))}
    _check(result["register"] == plan["register"] and result["files"] == files, "trial register changed")
    pairs = dict(tapped=args.tapped, backing=args.backing)
    inputs = [args.request, args.report, args.source_policy, *args.tapped, *args.backing]
    if args.clamped:
        inputs.append(args.clamped)
    hashes = {path: _sha256(_file(path)) for path in inputs}
    joint = BackedJoint.model_validate_json(args.request.read_bytes())
    baseline = json.loads(args.report.read_bytes())
    _check(baseline.get("ok") is True and baseline["input_sha256"] == spec_digest(joint.model_dump(mode="json")),
           "request and baseline report disagree")
    work = None if args.offline else _saved_run(root, result, plan)
    with TemporaryDirectory() as tmp:
        folder = Path(tmp).resolve() if args.offline else root
        policy = Policy(folder, folder / "unused", read_allow=Policy.load(args.source_policy).read_allow)
        server.init(CadService(policy))
        references = trial._source_plan(policy, pairs.values(), uses, plan)
        if args.clamped:
            trial._counterbore_sources(policy, [args.clamped], references)
            pairs["clamped"] = args.clamped
        members, replacements = {}, {}
        for role, pair in pairs.items():
            replacements[role], members[role] = _replace(
                role, pair, joint, result, plan, references, policy, work, folder)
        if args.pin is not None:
            replacements["neighbors"], members["pin"] = _replace_pins(
                args.pin, joint, result, plan, policy, work, folder)
        report = _screen(joint, baseline, replacements)
        if work:
            _saved_run(root, result, plan)
            for role, member in members.items():
                name = member["model"]
                verify = _saved_part if role == "pin" else _saved_plate
                verify(root, work, result, name, result["step_checks"][name])
        for source in (joint.clamped, joint.tapped, joint.backing, *joint.neighbors.values()):
            _load(policy, source.part)
        for screw in joint.options:
            _load(policy, screw.source)
        for role in pairs:
            member = members[role]
            trial._source_bytes(policy, result["step_checks"][member["model"]]["assembly_reference"])
        _check(_sha256(result_path) == args.result_sha256 and _sha256(uses_path) == result["uses_sha256"]
               and all(_sha256(_file(path)) == digest for path, digest in hashes.items()),
               "trial inputs changed during replay")
    return dict(ok=True, status="hold", mode="offline_nominal" if args.offline else "saved_step_replay",
                saved_run_checked=bool(work), native_verified=False, thread_verified=False, strength_verified=False,
                assembly_authorized=False, production_release=False, purchase_authorized=False,
                project=result["project"], result_sha256=args.result_sha256, report_sha256=hashes[args.report],
                policy_sha256=hashes[args.source_policy], baseline_input_sha256=baseline["input_sha256"],
                replay_input_sha256=report["input_sha256"], members=members, sites=report["sites"],
                candidates=report["candidates"], unresolved=report["unresolved"], scope=report["scope"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key in ("result", "request", "report", "source-policy"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--result-sha256", required=True)
    for role in ("tapped", "backing"):
        parser.add_argument("--" + role, type=Path, required=True, nargs=2, metavar=("PLATE_REQUEST", "PLATE_REPORT"))
    parser.add_argument("--clamped", type=Path, metavar="REGISTRATION",
                        help="replace the counterbored member from the same run using its --counterbore-source JSON")
    parser.add_argument("--pin", metavar="PART_NO",
                        help="replace every Pin0..PinN neighbor with one registered plain or flanged trial pin")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--uses", type=Path, help="original input list for offline preflight only")
    args = parser.parse_args(argv)
    previous = server._svc
    try:
        result = review(args)
    except Exception as exc:
        result = dict(ok=False, native_verified=False, assembly_authorized=False,
                      production_release=False, purchase_authorized=False,
                      error=exc.to_dict()["error"] if isinstance(exc, CadError) else str(exc))
    finally:
        server._svc = previous
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
