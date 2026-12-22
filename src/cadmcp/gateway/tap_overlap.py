"""Bind tap callouts and assembly interference evidence to unchanged local files."""
import json
import math
from pathlib import Path

from ..changeset import _sha256
from ..drawing_set import ReviewFile, reviewed_sheet
from ..ir.resolve import resolve_part
from ..learn.tap_overlap import audit_taps
from ..pdf_delivery import _compact_text, verify_hole_note_print
from .station_input import _bytes, _check, _screw_study
from .thread_review import _source_path


def _leader(group, row, native):
    from ..adapters.solidworks.hole_note_print import _matches_rim, _text

    text = _compact_text(group.callout)
    displayed = "".join(f["text"] for f in row["fragments"])
    matching = [n for n in native if n.get("view") == row["view"] and n.get("id") == row["name"]
                and n.get("sheet") == row["page"]]
    if len(matching) != 1:
        raise ValueError(f"{group.name}: missing or duplicate native annotation")
    note, = matching
    if (row["status"] != "verified" or row.get("layout_status") != "clear"
            or row.get("frame_status") != "clear" or row.get("leader_attached") is not True
            or row.get("view_role") != group.face or _compact_text(displayed) != text
            or _compact_text(_text(note["text"])) != text or _compact_text(row["text"]) != text
            or not any(abs(d-group.drill) <= .001 for d in note["circular_leader_diameters_mm"])):
        raise ValueError("unverified tap note, view or leader")
    circle = row["leader_circle"]
    indices = [inst.index for inst in group.instances if _matches_rim(
        circle, dict(center_mm=inst.xyz, axis=inst.normal, diameter_mm=group.drill))]
    if len(indices) != 1:
        raise ValueError(f"{group.name}: ambiguous leader or wrong tapped hole entry")
    return dict(leader_index=indices[0], view=row["view"], note=row["name"], text=row["text"])


def _sheet(policy, member, load):
    ref = member.drawing
    if not ref:
        return None
    path, data = load(ref)
    sheet, info = reviewed_sheet(data, ref.drawing, "part")
    if (info["model_sha256"] != member.native_sha256 or info["title"]["PartNo"] != member.part.part_no
            or Path(info["model"]).stem != member.part.name):
        raise ValueError("drawing and receiving model disagree")
    if info["title"].get("Revision") != member.revision:
        raise ValueError("unexpected tap drawing revision")
    files = {_source_path(policy, name, (".slddrw", ".sldprt")): h
             for name, h in sheet["native"]["native_sha256"].items()}
    name = sheet["pdf"]["file"]
    if Path(name).name != name or any(c in name for c in "/\\:"):
        raise ValueError("expected a sibling review PDF")
    pdf = _source_path(policy, str(path.parent / name), (".pdf",))
    files[pdf] = info["pdf_sha256"]
    _check(all(_sha256(f) == h for f, h in files.items()), "tap review files changed")
    if member.saved_notes:
        _, saved = load(member.saved_notes)
        if saved["sheet"] != info or saved["review_sha256"] != ref.sha256:
            raise ValueError("saved leader evidence belongs to another drawing")
        records = saved["notes"]
    else:
        records = sheet["pdf"].get("hole_note_print_checks", [])
    # Only use the native coordinates. Discard previously computed PDF verdicts.
    fields = ("page", "sheet", "view", "name", "text", "bounds_mm", "height_mm", "fragments",
              "view_role", "leader_circle", "leader_attached", "measurement_error")
    notes = [{k: n[k] for k in fields if k in n} for n in records]
    if not 1 <= len(notes) <= 512:
        raise ValueError("missing or oversized saved hole note evidence")
    verified = verify_hole_note_print(pdf, notes, review_content=True)
    result = {}
    for group in resolve_part(member.part).holes:
        if group.name not in member.groups:
            continue
        matches = [r for r in verified if _compact_text(r["text"]) == _compact_text(group.callout)
                   and r.get("view_role") == group.face]
        if len(matches) != 1:
            raise ValueError(f"{member.part.name}/{group.name}: expected one {group.face} callout "
                             f"{group.callout!r}, found {len(matches)} in {ref.drawing}")
        row, = matches
        result[group.name] = dict(_leader(group, row, sheet["native"]["note_details"]),
                                  review_sha256=ref.sha256, drawing_sha256=info["drawing_sha256"],
                                  pdf_sha256=info["pdf_sha256"], title=info["title"], pending=info["pending"])
    _check(all(_sha256(f) == h for f, h in files.items()), "tap review changed during validation")
    return result


def _screw_sheet(policy, ref, load, study, parts, result):
    from ..drawing_set import assembly_rows, check_design_signature
    from ..pdf_delivery import verify_technical_note_print
    from ..screw_notes import check_screw_notes, plan_screw_notes

    path, evidence = load(ref)
    _, structure = load(ReviewFile(file=study.structure, sha256=study.structure_sha256))
    sheet, info = reviewed_sheet(evidence, ref.drawing, "assembly")
    rows = assembly_rows(evidence, sheet, info, structure)
    drawing = _source_path(policy, sheet["file"], (".slddrw",))
    pdf = _source_path(policy, str(path.parent / sheet["pdf"]["file"]), (".pdf",))
    _check(pdf.parent == path.parent and pdf.name == sheet["pdf"]["file"]
           and _sha256(drawing) == info["drawing_sha256"] and _sha256(pdf) == info["pdf_sha256"],
           "mix-up drawing or PDF changed")
    check_design_signature(pdf, sheet, info)
    plan = plan_screw_notes(parts, rows, result)
    block, = [n for n in sheet["pdf"]["technical_note_print_checks"] if n.get("role") != "face_note"]
    record = {k: block[k] for k in ("page", "name", "text", "bounds_mm")}
    printed, = verify_technical_note_print(pdf, [record], review_content=True)
    check_screw_notes(plan, sheet["native"]["note_details"], printed)
    output = check_screw_notes(plan, sheet["native"]["native_notes"], printed)
    _check(_sha256(drawing) == info["drawing_sha256"] and _sha256(pdf) == info["pdf_sha256"],
           "mix-up drawing changed during review")
    return dict(output, review_sha256=ref.sha256, sheet=info)


def tap_overlaps(policy, study, *, mixup_candidates=None, replays=None, sheet=None):
    def load(ref):
        path = _source_path(policy, ref.file, (".json",))
        return path, json.loads(_bytes(path, 32 << 20, ref.sha256))

    def evaluate(request, parts, paths, report):
        sheets = [_sheet(policy, member, load) for member in study.receivers]
        result = audit_taps(request, parts, paths, report=report, drawings=sheets, mixup_candidates=mixup_candidates)
        if sheet is not None:
            result["mixups"]["drawing_notes"] = _screw_sheet(policy, sheet, load, study, parts, result)
        if replays is not None:
            from ..learn.screw_mixups import verify_mixup

            if not 1 <= len(replays) <= 16 or len({r.assembly_sha256 for r in replays}) != len(replays):
                raise ValueError("expected 1 to 16 distinct trial assemblies")
            verified = []
            for replay in replays:
                _, snapshot = load(replay.structure)
                _, observed = load(replay.interference)
                checked = verify_mixup(request, parts, result, replay, snapshot, observed)
                for native, expected in snapshot["native_sha256"].items():
                    suffix = ".sldasm" if native == observed["file"] else ".sldprt"
                    path = _source_path(policy, native, (suffix,))
                    _check(_sha256(path) == expected, "trial source changed")
                verified.append(checked)
            result["mixups"]["replays"] = verified
        return result

    return _screw_study(policy, study, evaluate, interference=study.interference)
