"""Bind a freshly compiled part and its review drawing to one existing SW 2024 executor."""
import hashlib
import inspect
import re

from ..native import NativeOp
from .adapter import SolidWorksAdapter
from .executor import SwExecutor, release_document_references
from .memory import cad_processes, require_headroom
from .parallel import _desktop_lock_state


def compile_stages(plan):
    drawing = (plan or {}).get("drawing", {})
    if (not plan or plan.get("status") != "offline_replayed" or drawing.get("status") != "offline_planned"
            or any(stage.get("production_release") is not False for stage in (plan, drawing))):
        raise ValueError("part or review drawing withheld")
    stages = [[NativeOp(**row) for row in stage["operations"]] for stage in (plan, drawing)]
    part, sheet = stages
    for ops in stages:
        for op in ops:
            inspect.signature(getattr(SwExecutor, "op_" + op.op)).bind(None, **op.args)
    bend = bool(part and part[-1].args.get("name", "").startswith("BendReview_"))
    verify = "verify_bend_review" if bend else "verify_turned_dimensions"
    if ([op.op for op in part[-2:]] != ["verify_port_body", "save_as"]
            or [op.op for op in sheet[-3:]] != [verify, "save_as", "export"]):
        raise ValueError("incomplete review stages")
    name = part[-1].args["name"]
    model = name + ".SLDPRT"
    target = name + "_Review"
    view = sheet[2].args
    props = part[2].args["properties"]
    fields = sheet[1].args["properties"]
    export = sheet[-1].args
    notes = export.get("expected_notes", [])
    if bend:
        from .bend_readback import check_binding

        check_binding(part, fields, plan)
        proof = sheet[-3].args
        views = [op.args for op in sheet if op.op == "model_view"]
        if (proof != export.get("expected_bend") or proof["model"] != model
                or [v["view"] for v in views] != ["right", "front"]
                or any(v["model"] != model or not v["from_saved_part"] for v in views)
                or [op.args for op in sheet if op.op == "overall_dimension"] != proof["targets"]
                or len(proof["targets"]) != 3 or props["CADMCP_ARC_SHA256"] != plan["arc_sha256"]
                or fields["CADMCP_ARC_SHA256"] != plan["arc_sha256"]
                or not plan["difference"]["same_solid"] or not plan["replay"]["passed"]
                or not plan["source"]["passed"]):
            raise ValueError("bend review binding mismatch")
    if (not re.fullmatch(r"(?:TurnedReview|InsertReview|BendReview)_[0-9a-f_]+", name)
            or part[-1].args["ext"] != ".SLDPRT" or drawing["model"] != model
            or view.get("model") != model or not view.get("from_saved_part")
            or sheet[-2].args != dict(name=target, ext=".SLDDRW")
            or props["CADMCP_SPEC_SHA256"] != fields["CADMCP_SPEC_SHA256"]
            or fields.get("DesignedBy") != "AI" or fields.get("CADMCP_REVIEW") != "hold"
            or not export.get("required") or not export.get("reopen_saved") or export["format"] != "pdf"
            or not any("禁止投产" in line for line in notes) or notes != sheet[-3].args.get("expected_notes")):
        raise ValueError("review binding mismatch")
    return stages, [model, target+".SLDDRW", target+".pdf"]


def execute_stages(stages, names, identity, out, result, *, arc=None, pivot=None):
    if pivot is not None:
        from . import pivot_readback

        if arc is not None or not out.is_absolute() or out.is_symlink() or any(out.iterdir()):
            raise ValueError("pivot review requires a fresh isolated directory")
        pivot_readback.check(pivot, stages, names, recompile=True)
    elif (re.fullmatch(r"TurnedReview_[0-9a-f]{24}\.SLDPRT", names[0])
          or any(getattr(op, "args", {}).get("feature") in ("PivotBlank", "PivotBore")
                 or getattr(op, "args", {}).get("properties", {}).get("CADMCP_SCOPE") == "pivot_geometry"
                 for op in stages[0])):
        raise ValueError("missing pivot trial evidence")
    if arc is not None:
        arc.check(stages, names)
        if not out.is_absolute() or out.is_symlink() or any(out.iterdir()):
            raise ValueError("arc review requires a fresh isolated directory")
    elif names[0].startswith("ArcMateReview_"):
        raise ValueError("missing arc mate trial evidence")

    def require_unlocked():
        if _desktop_lock_state(identity["pid"]) != "unlocked":
            raise ValueError("review requires the original unlocked desktop")

    require_unlocked()
    require_headroom(4096)
    adapter = SolidWorksAdapter("2024", recovery_host=identity)
    ex = adapter._executor()
    part, drawing, pdf = [out / name for name in names]
    bend = part.name.startswith("BendReview_")
    if bend:
        from . import bend_readback
        bend_readback.check_target(stages[0], part, out, result)
    if arc is not None:
        from . import arc_mate_readback
    cold_step = arc is not None or pivot is not None
    if cold_step:
        readback = arc_mate_readback if arc is not None else pivot_readback
        proof_key = "arc_mate_readback" if arc is not None else "pivot_readback"
        step = part.with_suffix(".step")
    if bend or cold_step:
        def guard():
            require_unlocked()
            require_headroom(4096)
            sw_pids = {pid for pid, image in cad_processes().items() if image == "sldworks.exe"}
            if (sw_pids != {identity["pid"]}
                    or adapter.project_connection_identity() != identity or adapter.sw.CommandInProgress):
                raise ValueError("review requires the original isolated desktop")

        if cold_step:
            guard()
    result["saved"] = {}
    for index, (label, path, ops) in enumerate(zip(("part", "drawing"), (part, drawing), stages)):
        result["stage"] = label
        require_unlocked()
        require_headroom(4096)
        current = adapter.project_connection_identity() if index else adapter.project_host_identity()
        if current != identity or any((out / n).exists() for n in names[index:]):
            raise ValueError("desktop changed or output already exists")
        if index and (ex.saved_path != part or ex.model.GetSaveFlag()
                      or adapter.sw.GetDocumentCount() != 1 or adapter.sw.CommandInProgress):
            raise ValueError("saved part no longer isolated")
        if bend and index:
            guard()
            bend_readback.check_current(adapter, ex, part, result["bend_readback"])
        if cold_step:
            guard()
            if arc is not None:
                arc.check(stages, names)
            else:
                pivot_readback.check(pivot, stages, names)
            if index:
                readback.check_current(adapter, ex, part, result[proof_key])
        result["execution_started"] = True
        if arc is not None and index:
            receipt = arc.draw(adapter, ex, out, (part, drawing, pdf), guard, result)
        elif pivot is not None and index:
            receipt = pivot_readback.draw(adapter, ex, pivot, ops, out, (part, drawing, pdf), guard, result)
        else:
            receipt = ex.run(ops, out, label)
        if receipt["status"] != "ok" or ex.saved_path != path or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"review stopped at {label}, inspect {label}.oplog.json")
        result["saved"][label] = str(path)
        if pivot is not None and not index:
            result["stage"] = "reopen_part"
            result[proof_key] = pivot_readback.reopen(adapter, ex, part, pivot, guard)
            result["stage"] = "verify_step"
            pivot_readback.check_export(adapter, ex, pivot, part, step, guard, result)
            result["saved"]["step"] = str(step)
        if arc is not None and not index:
            result["stage"] = "reopen_part"
            proof = arc_mate_readback.reopen(adapter, ex, part, ops, guard, part=arc.part)
            result["arc_mate_readback"] = proof
            if any(proof[k] != arc.manifest[k] for k in ("spec_sha256", "source_sha256")):
                raise ValueError("arc mate model does not match the selected trial")
            result["stage"] = "verify_step"
            guard()
            arc.check_export(ex, step, result)
            result["saved"]["step"] = str(step)
        if bend and not index:
            result["stage"] = "reopen_part"
            result["bend_readback"] = bend_readback.reopen(adapter, ex, part, ops, guard)
    proof = ex.readback["drawing_pdf_inspection"]
    with pdf.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if proof["planned_note_check"]["status"] != "verified" or digest != proof["sha256"]:
        raise ValueError("review PDF evidence mismatch")
    result["saved"]["pdf"] = str(pdf)
    result.update(pdf_sha256=digest, note_check=proof["planned_note_check"], stage="unload")
    require_unlocked()
    if bend:
        guard()
        bend_readback.check_digest(part, result["bend_readback"]["part_sha256"])
    if cold_step:
        def verify_files():
            guard()
            for file, expected in ((part, result[proof_key]["part_sha256"]),
                                   (step, result["step_readback"]["sha256"]),
                                   (drawing, result["drawing_sha256"]), (pdf, digest)):
                readback.check_digest(file, expected)
        verify_files()
    resident = adapter._open_documents()
    if (adapter.project_connection_identity() != identity or adapter.sw.CommandInProgress
            or adapter.sw.GetDocumentCount() != len(resident) or drawing not in resident
            or not set(resident) <= {part, drawing} or any(doc.GetSaveFlag() for doc in resident.values())):
        raise ValueError("desktop or drawing changed before unload")
    del resident
    release_document_references(ex)
    adapter.unload_generated([drawing, part])
    if adapter.project_host_identity() != identity:
        raise ValueError("desktop changed after unload")
    if cold_step:
        verify_files()
    if bend:
        bend_readback.check_digest(part, result["bend_readback"]["part_sha256"])
