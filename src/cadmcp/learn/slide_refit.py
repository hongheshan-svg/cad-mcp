"""Trial-only replacement of one integral support, preserving the other parts and duty."""
from .rest_clamp import force_window
from .rest_slide import plan_slide
from .slide_service import assess_removal, seat_window


def _bands(statics):
    return [b["force_n"] for b in statics["bands"] if b["contained"]]


def _clear(slide):
    return all(r["vertical_clearance"]["seat_projection"]["selected_lift_sufficient"]
               for r in slide["removal"]["assemblies"])


def _unchanged_parts(result, model):
    return [j["part"] for j in result["trial_jobs"] + result["slide"]["trial_jobs"]
            if j["part"]["name"] != model] + [result["guide_screw"]["part"], result["slide"]["fixings"]["part"]]


def refit_seat(project, report, exports, paths, batch, study, solids, original):
    from ..station_support import plan_supports

    spec = study.refit
    slide = original["slide"]
    counts = dict(tested=0, seat_clearance=0, force_band=0)
    out = dict(status="hold", production_release=False, service_authorized=False,
               request=spec.model_dump(mode="json"), screening=counts)
    tasks = [t for t in batch.tasks if t.model == spec.model]
    if len(tasks) != 1:
        raise ValueError("expected a unique seat model to refit")
    if _clear(slide):
        return dict(out, reason="baseline_seat_projection_sufficient")
    task = tasks[0]
    assembly, = [a for a in slide["assemblies"] if a["components"][0]["source"] == "part:"+spec.model]
    clamp = original["clamp"]
    bands = _bands(clamp["statics"])
    if not bands:
        return dict(out, reason="no_contained_force_band")
    x, y = clamp["points_xy_mm"][1]
    lift = slide["drive_clearance"]["selected_stroke_mm"]
    trial = batch.model_copy(deep=True)
    trial.clamp.half_spans_mm = [x]
    trial.clamp.offsets_y_mm = [y]
    grid = next(t.grid for t in trial.tasks if t.model == spec.model)
    grid.pitch_mm, grid.x_pitch_mm = spec.pitch_mm, spec.x_pitch_mm
    grid.pad_diameter_mm = spec.pad_diameter_mm

    def accept(points):
        if counts["tested"] >= 4096:
            raise ValueError("seat refit search budget exceeded")
        counts["tested"] += 1
        base = task.base_thickness_mm
        bosses = [(str(i), u, grid.pad_diameter_mm, base+task.pad_height_mm)
                  for i, (u, _) in enumerate(points)]
        window = seat_window(assembly, lift, clamp["trial"]["travel"], slide["fixings"]["part"]["parameters"],
                             base, bosses, spec.relative_x_error_mm)
        if not window["selected_lift_sufficient"]:
            counts["seat_clearance"] += 1
            return False
        limits = force_window([(task.model, points, grid.pad_diameter_mm)], trial.clamp, x, y)
        if not limits or any(b not in _bands(limits) for b in bands):
            counts["force_band"] += 1
            return False
        return True

    proposal = plan_supports(project, report, exports, paths, trial, layout_filters={task.model: accept})
    out["support_checks"] = {r["task"]["model"]: r["reason"] for r in proposal["results"]}
    if not proposal.get("service_trials"):
        return dict(out, reason="support_or_clamp_unresolved")
    new = proposal["slide"] = plan_slide(project, proposal, study, *solids)
    if (new["assemblies"] != slide["assemblies"] or new["drive_clearance"] != slide["drive_clearance"]
            or _unchanged_parts(original, task.model) != _unchanged_parts(proposal, task.model)
            or proposal["clamp"]["points_xy_mm"] != clamp["points_xy_mm"]
            or any(b not in _bands(proposal["clamp"]["statics"]) for b in bands)):
        return dict(out, reason="original_setup_not_preserved")
    new["removal"] = assess_removal(proposal, paths, x_error=spec.relative_x_error_mm)
    if not _clear(new):
        return dict(out, reason="seat_projection_unresolved")
    return dict(out, reason="trial_candidate", preserved_force_bands_n=bands, candidate=proposal)
