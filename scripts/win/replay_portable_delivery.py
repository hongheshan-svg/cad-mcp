"""Resume a portable B delivery on a licensed SolidWorks or Creo node and verify C."""
from __future__ import annotations

import argparse
import json
import sys
from functools import partial
from pathlib import Path

import anyio
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cadmcp.commercial_evidence import (MANIFEST, PORTABLE, RECEIPT, REISSUE_B_Y as PRIOR_Y, REPLAY_C_Y as NEXT_Y,
                                       REPLAY_REPORT, _check_package, _json_report, archive_file_hashes, capture_restored_work, collect_portable_replay,
                                       inspect_plate_hole_print, verify_plate_revision, verify_portable_evidence,
                                       verify_portable_replay, verify_replay_drawing_content)
from cadmcp.drawing_quality import verify_relocated_dimension_evidence
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.pdf_delivery import inspect_drawing_pdf
from cadmcp.policy import Policy
from cadmcp.release import PublishedRevision, _file

from scripts.win.accept_commercial import (ROOT, file_digest, mcp_call, require, server_env,
                                           require_clear_assembly_measurement, require_dimensions, require_drawing_revisions,
                                           require_native, require_plate_holes, require_references, require_relocated_assembly_boms,
                                           require_relocated_drawing_prints, require_relocated_tolerances, require_working_drawing_pdfs,
                                           verify_delivery_artifacts, verify_published_drawing_pdfs)

def package_hashes(report, digest):
    return {**{name: row["sha256"] for name, row in report["files"].items()}, RECEIPT: digest}


def verify_restored_delivery(resumed, before, manifest, work):
    require(resumed.get("spec_sha256_verified") is True and set(resumed["restored_models"]) == before.specs.keys(),
            "Restoration lost registered and verified B specifications")
    hashes = {name: file_digest(_file(work, name)) for name in before.documents}
    require(resumed.get("restored_pdfs", {}).keys() == before.drawing_pdfs.keys(), "Restoration lost B drawing PDFs")
    for name, (relative, digest) in before.drawing_pdfs.items():
        pdf = _file(work, relative)
        hashes[relative] = file_digest(pdf)
        require(Path(resumed["restored_pdfs"][name]).resolve() == pdf and hashes[relative] == digest,
                f"Restoration replaced the delivered PDF for {name}")
    require_relocated_drawing_prints(manifest, resumed.get("restored_drawing_print_verifications", {}), hashes)
    verify_relocated_dimension_evidence(before.drawing_dimension_verifications,
                                         resumed.get("restored_drawing_dimension_verifications", {}), hashes)
    workbooks = resumed.get("restored_bom_workbooks", {})
    require(workbooks.keys() == before.assembly_bom_verifications.keys(), "Restoration lost the B assembly workbook")
    workbook_root = work.parent / "out" / "base-delivery"
    for drawing, row in before.assembly_bom_verifications.items():
        relative = row["workbook"]["file"]
        workbook = _file(workbook_root, relative)
        require(Path(workbooks[drawing]).resolve() == workbook, f"Restoration returned the wrong workbook for {drawing}")
        hashes[relative] = file_digest(workbook)
    require_relocated_assembly_boms(manifest, resumed.get("restored_assembly_bom_verifications", {}), hashes)
    require_relocated_tolerances(manifest, resumed.get("restored_drawing_tolerance_verifications", {}), hashes)
    return hashes


async def verify_geometry(call, plate, y, *, assembly=None, parts=()):
    observed = await call("cad_open_existing", path=str(plate), native_readback=True)
    require_native(observed, plate, "part")
    require_plate_holes(observed, 12, 7, centers=((-25, 0), (25, y)))
    if assembly is not None:
        measurement = await call("cad_check_interference", file=str(assembly))
        expected = {str(path): file_digest(path) for path in (assembly, *parts)}
        require(measurement["method"] == "exact" and measurement["count"] == 0
                and measurement["native_sha256"] == expected, "Native interference check did not verify the saved fixture")
    return observed


def verify_archive_prints(commit, manifest, before, release, plate_drawing, plan, output):
    drawings = {name for name, spec in before.specs.items() if isinstance(spec, DrawingSpec)}
    proofs = verify_published_drawing_pdfs(commit, manifest, drawings, require_views=True, require_regeneration=True,
                                           require_native_layout=True, require_dimensions=bool(before.drawing_dimension_verifications))
    pdf = _file(release, manifest["published_pdfs"][plate_drawing])
    preview = output / "plate-C.png"
    rendered = inspect_drawing_pdf(pdf, plan["sheet_size"], preview, expected_views=plan["views"])
    contours = inspect_plate_hole_print(preview, rendered["size_mm"], plan["views"], right_y=NEXT_Y, excluded_y=PRIOR_Y)
    return {"published_pdfs": proofs, "plate_preview": preview.name, "plate_preview_sha256": file_digest(preview),
            "plate_hole_contours": contours, "verified_native_drawing_layouts": commit["verified_native_drawing_layouts"],
            **({"verified_drawing_dimensions": commit["verified_drawing_dimensions"]}
               if before.drawing_dimension_verifications else {})}


async def replay(call, selected, evidence, output, acceptance, verified, report):
    project, plate = verified["project"], verified["reissue"]["plate"]
    base = evidence / PORTABLE / "B"
    archive, sender = base / "archive", base / "sent"
    manifest, archive_digest = _json_report(archive, MANIFEST)
    sent, sender_digest = _json_report(sender, RECEIPT)
    require(archive_digest == verified["revisions"]["B"]["archive_manifest_sha256"]
            and sender_digest == acceptance["portable_evidence"]["revisions"]["B"]["sent_report_sha256"],
            "Portable B records changed after offline verification")
    hashes = {**archive_file_hashes(manifest), MANIFEST: archive_digest}
    before = PublishedRevision.from_report(Policy(archive, archive), archive, project, "B", manifest, archive_digest)
    source_target = acceptance["target"]
    listed = await call("cad_list_targets")
    target = next((value for value in listed["targets"] if value["id"] == selected), None)
    require(target is not None, f"Unavailable receiving target {selected}: {listed['unavailable'].get(selected, 'not configured')}")
    require(all(target[key] == source_target[key] for key in ("cad", "adapter")),
            f"B requires a native {source_target['cad']} worker")
    caps = (await call("cad_get_capabilities", target=selected))["capabilities"]
    require(caps.get("revise_plate_holes") in {"partial", "full"},
            "Receiving CAD cannot revise plate holes. Use holes_via: cut on SolidWorks.")
    report.update(project=project, sender_target=source_target, receiver_target=target)

    started = await call("cad_change_begin", project="Replay_Receive", target=selected)
    receive_root = Path(started["workspace"]).resolve() / "out" / "received"
    require(receive_root.is_relative_to(output / "workspaces"), "Receiver started outside the isolated workspace root")
    receipt = await call("cad_receive_delivery", path=str(sender))
    received = Path(receipt["directory"]).resolve()
    require(received == receive_root / project / "B" and receipt["target_version"] == target["version"]
            and receipt["cad"] == target["cad"] and receipt["source_delivery_report_sha256"] == sender_digest,
            "Receiver did not identify the verified B sender and receiving node")
    received_hashes = verify_delivery_artifacts(receipt, manifest, hashes)
    require(all(receipt["files"][name]["received_sha256"] == row["sha256"] for name, row in sent["files"].items()),
            "Receiver consumed native or companion bytes from a different B delivery")
    receipt_digest = file_digest(received / RECEIPT)
    lineage = {"archive_manifest_sha256": archive_digest, "delivery_report_sha256": receipt_digest}
    _check_package(received, {**received_hashes, RECEIPT: receipt_digest})
    report["base_delivery"] = {**lineage, "sender_report_sha256": sender_digest, "receipt": str(received / RECEIPT)}

    resumed = await call("cad_change_begin", project=project, target=selected, base_delivery=str(received))
    work = Path(resumed["workspace"]).resolve() / "work"
    require(work.is_relative_to(output / "workspaces") and resumed.get("base_revision") == "B"
            and resumed.get("base_delivery") == lineage, "Workspace was not restored from this node's B receipt")
    restored = verify_restored_delivery(resumed, before, manifest, work)
    report["restored_work_sha256"] = capture_restored_work(output, work, manifest, restored)
    assembly, = (name for name, spec in before.specs.items() if isinstance(spec, AssemblySpec))
    plate_drawing, = (name for name, spec in before.specs.items() if isinstance(spec, DrawingSpec) and spec.model == plate)
    assembly_drawing, = (name for name, spec in before.specs.items() if isinstance(spec, DrawingSpec) and spec.model == assembly)
    drawings = {plate_drawing, assembly_drawing}
    dependents = drawings | {assembly}
    assembly_file = _file(work, before.published[assembly])
    plate_file = _file(work, before.published[plate])
    parts = {_file(work, name) for name in before.references[before.published[assembly]]}
    await verify_geometry(call, plate_file, PRIOR_Y, assembly=assembly_file, parts=parts)
    original = {path: file_digest(path) for path in (assembly_file, *parts)}

    hole = verified["reissue"]["hole"]
    move = {"name": plate, "moves": [{"group": hole["group"], "index": hole["index"], "y": NEXT_Y}]}
    preflight = await call("cad_move_plate_holes", **move, dry_run=True)
    require(not preflight["applied"] and set(preflight["planned_dependents"]) == dependents
            and all(file_digest(path) == digest for path, digest in original.items()),
            "C preflight missed dependents or changed a saved fixture file")
    edited = await call("cad_move_plate_holes", **move)
    require(edited["applied"] and set(edited["rebuilt_dependents"]) == dependents, "C did not rebuild the fixture dependents")
    after_plate = Path(edited["file"]).resolve()
    after_assembly = Path((await call("cad_get_model", name=assembly))["file"]).resolve()
    require(after_plate.is_relative_to(work) and after_assembly.is_relative_to(work)
            and file_digest(after_plate) != original[plate_file], "C edit did not change the restored native plate")
    interference = edited["assembly_verification"][assembly]
    require_clear_assembly_measurement(interference["before"], assembly_file, parts, digests=original)
    require_clear_assembly_measurement(interference["after"], after_assembly, (parts - {plate_file}) | {after_plate})
    require_working_drawing_pdfs(edited, drawings, work)
    plan = (await call("cad_get_model", name=plate_drawing))["plan"]
    commit = await call("cad_change_commit", revision="C", description="安装板右孔 Y 坐标从 5 mm 移到 -5 mm", by="CADMCP",
                        verify_drawing_views=True, verify_drawing_freshness=True, verify_assembly_bom=True, verify_native_layout=True,
                        verify_drawing_dimensions=bool(before.drawing_dimension_verifications),
                        verify_drawing_tolerances=bool(before.drawing_tolerance_verifications))
    release_root = output / "releases"
    release = Path(commit["release"]).resolve()
    require(release == release_root / project / "C" and not any((release.parent / rev).exists() for rev in ("A", "B")),
            "C was not published to the independent recipient release root")
    record, digest = _json_report(release, MANIFEST)
    final_hashes = {**archive_file_hashes(record), MANIFEST: digest}
    _check_package(release, final_hashes)
    result = PublishedRevision.from_report(Policy(release_root, release_root), release, project, "C", record, digest)
    restore, = (entry for entry in record["history"] if entry["op"] == "restore_delivery")
    expected_restore = {key: resumed[f"restored_{key}"] for key in
                        ("drawing_print_verifications", "assembly_bom_verifications", "drawing_tolerance_verifications",
                         "drawing_dimension_verifications")
                        if f"restored_{key}" in resumed}
    require(record.get("base_revision") == "B" and record.get("base_delivery") == lineage
            and restore["args"] == lineage and restore["result"] == expected_restore
            and result.revision_history == [*before.revision_history, commit["revision_entry"]]
            and commit["revision_entry"]["rev"] == "C" and record.get("specs_reusable") is True
            and all(record["gates"].values()), "C did not retain the received B lineage or pass release gates")
    views = {row["name"]: [view["type"] for view in row["planned_views"]]
             for row in acceptance["reissue"]["native_files"] if row["kind"] == "drawing"}
    change = verify_plate_revision(before, result, views, prior_y=PRIOR_Y, next_y=NEXT_Y)
    verify_replay_drawing_content(before, result)
    new_bom = result.assembly_bom_verifications[result.published[assembly_drawing]]
    archived_prints = verify_archive_prints(commit, record, before, release, plate_drawing, plan, output)
    prior_sheets = {row["name"]: row["sheet_size_mm"] for row in acceptance["reissue"]["native_files"] if row["kind"] == "drawing"}
    native_files, native_readback = [], {}
    await call("cad_change_begin", project="Replay_Readback", target=selected)
    for name, relative in result.published.items():
        native = _file(release, relative)
        spec = result.specs[name]
        artifact = {"name": name, "kind": spec.kind, "path": str(native), "sha256": final_hashes[relative]}
        if name == plate:
            observed = await verify_geometry(call, native, NEXT_Y)
        else:
            observed = await call("cad_open_existing", path=str(native), native_readback=True)
            require_native(observed, native, spec.kind)
        if spec.kind in {"assembly", "drawing"}:
            require_references(observed, {_file(release, item) for item in result.references[relative]})
        if isinstance(spec, DrawingSpec):
            inspection = record["release_references"][relative]["drawing_pdf_inspection"]
            views = plan["views"] if name == plate_drawing else inspection["planned_views"]
            artifact.update(sheet_size_mm=prior_sheets[name], planned_views=views)
            require_drawing_revisions(observed, result.revision_history)
            require(not observed.get("dangling") and observed["view_count"] == acceptance["reissue"]["native_readback"][name]["view_count"],
                    f"C native drawing lost views or has dangling items: {name}")
        if name == plate_drawing:
            require_dimensions(observed, (("linear", 80), ("linear", 50), ("linear", 12), ("ordinate", 15),
                                          ("ordinate", 65), ("ordinate", 25), ("ordinate", 20)))
        native_files.append(artifact)
        native_readback[name] = observed
    for folder, inventory in ((archive, hashes), (sender, package_hashes(sent, sender_digest)),
                              (received, {**received_hashes, RECEIPT: receipt_digest}), (release, final_hashes)):
        _check_package(folder, inventory)
    report["revision_c"] = {"change": change, "release": str(release), "sha256": final_hashes, "bom": new_bom,
                            "native_files": native_files, "native_readback": native_readback, **archived_prints}
    collect_portable_replay(output, report)


async def run(args, report):
    acceptance, _ = _json_report(args.evidence, "acceptance.json")
    verified = verify_portable_evidence(args.evidence, acceptance)
    report["portable_verification"] = verified
    workspaces, releases = args.output / "workspaces", args.output / "releases"
    policy = args.output / "policy.yaml"
    policy.write_text(yaml.safe_dump({"release_root": str(releases),
                                     "read_allow": [str(args.evidence / PORTABLE / "B" / "sent")]}), encoding="utf-8")
    command = ["-m", "cadmcp.cli", "serve", "--stdio", "--node-config", str(args.node_config),
               "--workspace", str(workspaces), "--policy", str(policy)]
    params = StdioServerParameters(command=sys.executable, args=command, cwd=ROOT, env=server_env())
    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
        await client.initialize()
        await replay(partial(mcp_call, client, report), args.target, args.evidence, args.output, acceptance, verified, report)
    report["portable_replay_verification"] = verify_portable_replay(args.evidence, acceptance, args.output,
                                                                   {**report, "status": "verified"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node-config", required=True, type=Path)
    parser.add_argument("--target", required=True)
    parser.add_argument("--evidence", required=True, type=Path, help="copied commercial acceptance directory")
    parser.add_argument("--output", required=True, type=Path, help="new isolated workspace, release and report directory")
    args = parser.parse_args()
    args.evidence, args.output, args.node_config = (path.resolve() for path in (args.evidence, args.output, args.node_config))
    if args.output.is_relative_to(args.evidence):
        parser.error("--output must be outside the source evidence directory")
    args.output.mkdir(parents=True, exist_ok=False)
    report = {"steps": []}
    try:
        anyio.run(run, args, report)
    except Exception as exc:
        report["error"] = repr(exc)
    report["status"] = "failed" if "error" in report else "verified"
    path = args.output / REPLAY_REPORT
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(path)
    return int(report["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
