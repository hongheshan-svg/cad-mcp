"""Plan or verify a single sheet of attached circular SW balloons against pinned print evidence."""
from collections import Counter
import json
import math
from pathlib import Path

from ..balloon_clearance import scan_clearance as _scan
from ..balloon_layout import verify_balloon_moves
from ..changeset import _sha256
from ..errors import CHECKS_NOT_PASSED, CadError
from .station_input import _bytes, _check
from .thread_review import _source_path


def _read(policy, ref, name, clearance, *, earlier=False):
    path = _source_path(policy, ref.file, (".json",))
    review = json.loads(_bytes(path, 32 << 20, ref.sha256))
    record, = [d for d in review["drawings"] if d["name"] == name]
    native, pdf = record["native"], record["pdf"]
    file = record["file"]
    hashes = native["native_sha256"]
    _check(native["status"] == pdf["status"] == "verified" and native["dangling_annotations"] == []
           and native["dangling"] == 0 and pdf["page_count"] == 1 and file == pdf["drawing_file"]
           and pdf["native_sha256"] == hashes and native["external_native_sha256"] == pdf["external_native_sha256"] == {}
           and Path(file).suffix.lower() == ".slddrw", "expected verified native SW drawing and print")
    graph = pdf["loaded_native_references"]
    assembly, = graph[file]
    _check(Path(assembly).suffix.lower() == ".sldasm" and set(graph) == {file, assembly}
           and set(hashes) == {file, assembly, *graph[assembly]} and graph[assembly]
           and all(Path(f).suffix.lower() == ".sldprt" for f in graph[assembly]), "expected one flat assembly")
    for source, digest in hashes.items():
        if not earlier or source != file:
            original = _source_path(policy, source, (".sldprt", ".sldasm", ".slddrw"))
            _check(_sha256(original) == digest, f"native file changed: {original.name}")
    page, = pdf["balloon_frame_print_checks"]
    tables = pdf["bom_print_checks"]
    _check(tables and all(t["page"] == 1 and t["status"] == "clear" and t["bounds_mm"] for t in tables),
           "missing verified BOM bounds")
    marks = native["native_bom"]["balloons"]
    _check(all(len(m["occurrences"]) == 1 for m in marks)
           and Counter((m["view"], m["item"]) for m in marks)
           == Counter((m["view"], m["item"]) for m in page["balloons"]), "unverified BOM balloon identities")
    bom, = [b for a in review["assemblies"] if a["file"] == assembly for b in a["boms"] if b["drawing"] == file]
    link = bom["drawing_bom_verification"]
    _check(bom["status"] == "verified" and link["file"] == file and link["sha256"] == hashes[file]
           and len(link["rows"]) == bom["lines"] == len(graph[assembly])
           and {r["file"] for r in link["rows"]} == set(graph[assembly])
           and len({r["item"] for r in link["rows"]}) == len(link["rows"])
           and Counter((m["view"], m["item"], tuple(m["occurrences"])) for m in marks)
           == Counter((t["view"], str(r["item"]), tuple(t["occurrences"]))
                      for r in link["rows"] for t in r["balloon_targets"]), "unverified native BOM targets")
    output = _source_path(policy, str(path.parent / pdf["file"]), (".pdf",))
    _check(output.parent == path.parent and output.name == pdf["file"], "expected a sibling PDF")
    result = _scan(_bytes(output, 64 << 20, pdf["sha256"]), page, [t["bounds_mm"] for t in tables], clearance)
    result.update(drawing=file, drawing_sha256=hashes[file], pdf_sha256=pdf["sha256"], review_sha256=ref.sha256)
    return result, record, page, review, link["rows"]


def _verify(before, after):
    plan, original, page, previous, old_bom = before
    result, current, final, review, bom = after
    file = result["drawing"]
    edits = plan.get("proposed_edits")
    _check(plan["status"] == "simulation_only" and result["status"] == "no_detected_conflict"
           and previous["change_id"] == review["change_id"] and file == plan["drawing"]
           and result["drawing_sha256"] != plan["drawing_sha256"]
           and result["dimension_lines"] == plan["dimension_lines"]
           and old_bom == bom and original["native"]["native_bom"] == current["native"]["native_bom"]
           and original["pdf"]["loaded_native_references"] == current["pdf"]["loaded_native_references"],
           "drawing, dimensions, BOM or remaining conflicts differ")
    for path, digest in original["native"]["native_sha256"].items():
        if path != file:
            _check(current["native"]["native_sha256"][path] == digest, "referenced model changed")
    for field in ("technical_note_print_checks", "title_metadata_print_checks"):
        _check(original["pdf"].get(field) == current["pdf"].get(field),
               f"printed drawing information changed after balloon move: {field}")
    edit, = [e for e in review["edits"] if e["file"] == Path(file).name and e["edits"] == edits
             and e["saved_edit_verification"]["sha256"] == result["drawing_sha256"]]
    verified = edit["saved_edit_verification"]["bom_balloon_repairs"]
    _check(len(verified) == len(edits), "incomplete native balloon repair")
    verify_balloon_moves(page, final, edits)
    dimension = plan["dimension"]
    k = "xy".index(dimension["axis"])
    lo, hi = sorted((dimension["coordinate_mm"], dimension["boundary_mm"]))
    axis_min, axis_max = dimension["span_mm"]
    measured = []
    dependencies = edit["saved_edit_verification"]["reference_sha256"]
    _check(all(current["native"]["native_sha256"][f] == h for f, h in dependencies.items()),
           "repair uses other native sources")
    for target in edits:
        row, = [r for r in verified if all(r[k] == target[k] for k in ("sheet", "view", "name", "position_mm", "mode"))]
        mark, = [m for m in page["balloons"] if all(m[k] == target[k] for k in ("sheet", "view", "name"))]
        _check(row["item"] == mark["item"] and row["configuration"] and row["reference"] in dependencies
               and any(str(r["item"]) == row["item"] and r["file"] == row["reference"] for r in bom)
               and math.dist(row["saved_tip_mm"], mark["native_tip_mm"]) <= .1
               and any(m["view"] == row["view"] and m["item"] == row["item"] and m["occurrences"] == [row["instance"]]
                       for m in current["native"]["native_bom"]["balloons"]), "saved leader attachment differs")
        printed, = [m for m in final["balloons"] if all(m[k] == target[k] for k in ("sheet", "view", "name"))]
        box = printed["circle_bounds_mm"]
        gap = min(box[k]-lo, hi-box[k+2], box[1-k]-axis_min, axis_max-box[3-k])
        _check(gap >= plan["clearance_mm"], f"insufficient reprinted circle clearance for {row['item']}")
        measured.append(dict(item=row["item"], clearance_mm=round(gap, 4)))
    return dict(result, status="moves_verified", before_sha256=plan["drawing_sha256"], moved=plan["items"],
                measured=measured,
                saved_moves=verified)


def check_balloon_clearance(policy, review, drawing, clearance_mm, before=None):
    try:
        after = _read(policy, review, drawing, clearance_mm)
        if before is None:
            return after[0]
        return _verify(_read(policy, before, drawing, clearance_mm, earlier=True), after)
    except (KeyError, IndexError, AttributeError, OSError, ValueError, TypeError, OverflowError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"inconsistent balloon evidence: {exc}") from exc
