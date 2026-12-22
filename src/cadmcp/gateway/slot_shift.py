"""Read-only folded-angle design trial, isolated from native execution."""
from ..learn.slot_shift import rebuild
from ..learn.step_shoulders import _LIMIT
from .drawing_pool import DrawingJob
from .station_input import _bytes
from .sw_preflight import preflight
from .thread_review import _source_path


def summarize_trial(result):
    """Keep the decision and blockers without duplicating input geometry or queued specs."""
    mount = result["mount"]
    report = result["shift_trial"]
    report["job_count"] = len(report.pop("jobs"))
    if check := report.get("preflight"):
        check["findings"] = [dict(rule=f.get("rule"), severity=f["severity"], message=f.get("message"))
                             for doc in check.pop("documents") for f in doc["findings"]]
    return dict(status=result["status"], issues=result["issues"], production_release=False,
                reference_sha256=mount["request"]["reference_sha256"],
                mount_issues={side: mount[side]["issues"] for side in ("before", "after")},
                removed_count=len(result["removed"]), added_count=len(result["added"]),
                residual_after_slot_fill=result["residual_after_slot_fill"], shift_trial=report,
                **{k: result[k] for k in ("before_pdf_sha256", "before_labels") if k in result})


def trial(service, before, after, result, mount, request):
    source = _source_path(service.policy, request.baseline_file, (".json",))
    baseline = DrawingJob.model_validate_json(_bytes(source, 1 << 20, request.baseline_sha256))
    if (request.part_no.casefold() == (baseline.part.part_no or "").casefold()
            or request.part_no.endswith(".")):
        raise ValueError("a separate trial part number is required")
    path = _source_path(service.policy, request.reference_file, (".step", ".stp"))
    reference = _bytes(path, _LIMIT, mount.reference_sha256)
    report, part = rebuild(before, after, result, reference, mount, baseline.part, request)
    report.update(status="hold", jobs=[], baseline_sha256=request.baseline_sha256)
    if part is None:
        return report
    drawing = baseline.drawing.for_trial(part.name, "移槽试样，仅供评审，禁止投产。")
    job = DrawingJob(part=part, drawing=drawing)
    check = preflight(service, [job], None, None, 25.)
    report["preflight"] = check
    payload = dict(part=part.model_dump(mode="json"), drawing=drawing.planning_payload())
    if check["status"] != "compiled":
        report["issues"].append("drawing_preflight_hold")
    if not report["issues"]:
        report.update(status="review", jobs=[payload])
    elif request.export_step:
        report["review_spec"] = payload
    return report
