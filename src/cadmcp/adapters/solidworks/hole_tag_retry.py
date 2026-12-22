"""One bounded placement retry on an unsaved generated hole-table drawing."""
from pathlib import Path
from tempfile import TemporaryDirectory

from .executor import MM, OpFailed
from .plate_hole_table import _tags, verify_generated
from .table_process_notes import check_print


def adjusted(table, trial):
    if not trial or trial["status"] != "applied":
        return table
    moves = trial["moves"]
    return dict(table, tags=[dict(tag, at=moves[tag["text"]]["at_mm"]) if tag["text"] in moves else tag
                             for tag in table["tags"]])


def _preview(ex, table, path):
    ex.model.ClearSelection2(True)
    flags = ex.c.swSaveAsOptions_Silent | ex.c.swSaveAsOptions_Copy
    if ex.model.SaveAs3(str(path), 0, flags) or not path.is_file():
        return {}
    return check_print(path, table["rows"], **ex.readback["hole_table_region"], view_tags=table["tags"])


def _review(report):
    if report.get("status") != "verified":
        return {}
    return report.get("view_tags", {}).get("placement_review", {})


def acceptable(report, trial):
    review = _review(report)
    allowed = set(trial["remaining"]) if "remaining" in trial else set(trial["before"]) - trial["moves"].keys()
    return (review.get("status") in ("no_hit", "review") and not review["skipped"]
            and set(review["hits"]) <= allowed)


def _move(ex, table, keys):
    sheet, = ex._qi(ex.model, "DrawingDoc").GetViews()
    notes = _tags(ex, sheet, dict(rows=[dict(tag=row[0]) for row in table["rows"]],
                                  tag_owners={sheet[0].Name, ex.readback["hole_tag_view"]["name"]}))
    for tag in table["tags"]:
        key = tag["text"]
        if key in keys:
            x, y = tag["at"]
            if not notes[key].SetPosition2(x * MM, y * MM, 0.):
                raise OpFailed(f"Failed to position generated hole label {key}")
    del notes
    ex.op_rebuild_drawing_views()
    verify_generated(ex, table)


def retry(ex, table):
    if getattr(ex, "_new_sheet_id", None) != id(ex.model) or ex.saved_path is not None:
        raise OpFailed("Hole label retry requires a new unsaved drawing")
    with TemporaryDirectory(dir=ex.out_dir, prefix=".hole-labels-") as folder:
        first = _review(_preview(ex, table, Path(folder) / "before.pdf"))
        moves = first.get("proposed_moves")
        if not moves:
            return dict(status="unchanged", screen=first.get("status", "unmeasured"))
        targets = {t["text"] for t in table["tags"] if not t["origin"] and t.get("hole_rim_mm")}
        if ex.model.GetPathName() or not moves.keys() <= targets.intersection(first["hits"]):
            raise OpFailed("Invalid target for generated hole label retry")
        verify_generated(ex, table)
        trial = dict(status="applied", before=sorted(first["hits"]), moves=moves)
        revised = adjusted(table, trial)
        accepted = False
        try:
            _move(ex, revised, moves)
            report = _preview(ex, revised, Path(folder) / "trial.pdf")
            accepted = acceptable(report, trial)
        finally:
            if not accepted:
                _move(ex, table, moves)
        if not accepted:
            return dict(status="reverted", before=trial["before"], attempted=sorted(moves))
        trial["remaining"] = sorted(_review(report)["hits"])
        return trial
