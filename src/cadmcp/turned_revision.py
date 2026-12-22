"""Compare two independently replayed turned revisions at a declared common datum."""
import math
from typing import Annotated

from pydantic import Field

from .ir.common import Strict
from .port_shaft import ShaftStep
from .turned_evidence import ThreadCompanion, _matches, _purchase_lines, _THREAD


class PreviousRevision(Strict):
    source: ShaftStep
    purchase: ThreadCompanion
    alignment_basis: str = Field(min_length=1, max_length=240, pattern=r"\S")
    notes: list[str] = Field(min_length=1, max_length=3)
    check_phrases: list[str] = Field(default_factory=list, max_length=6)
    overtravel_mm: list[Annotated[float, Field(gt=0, le=100)]] = Field(default_factory=list, max_length=8)


def _phrase_checks(phrases, notes, lines):
    text = "".join("".join(lines).split())
    checks = []
    for phrase in phrases:
        if not (phrase.isprintable() and 0 < len(phrase.strip()) <= 35
                and any(phrase in note for note in notes)):
            raise ValueError("revision_phrase_not_in_previous_notes")
        checks.append(dict(phrase=phrase, found_in_current_page_text="".join(phrase.split()) in text))
    return checks


def _family(code, revision):
    if not code.endswith(revision) or code == revision:
        raise ValueError("revision_suffix_missing")
    return code[:-len(revision)]


def _summary(rows):
    od = [r for r in rows if r[0] == "外圆"]
    return dict(length_mm=round(od[-1][4]-od[0][3], 6),
                straight_bores_mm=[r[5] for r in rows if r[0].startswith("B") and r[1:3] == ("X", 0)
                                   and r[5] == r[6]],
                flat_lengths_mm=[round(r[4]-r[3], 6) for r in rows if r[0].startswith("F")])


def _delta(old_shape, new_shape):
    from .learn.step_pair import _common, _volume

    old, new = _volume(old_shape), _volume(new_shape)
    common = _common(old_shape, new_shape)
    if not 0 < common <= min(old, new)+1e-7:
        raise ValueError("revision_overlap_invalid")
    return dict(previous_mm3=old, current_mm3=new, shared_mm3=common,
                added_mm3=max(0., new-common), removed_mm3=max(0., old-common))


def compare_revision(previous, old_data, old_pdf, old_report, old_plan,
                     source, data, report, info, evidence, pdf, *, neighbor=None, plan=None):
    from .learn.port_envelope import _placed_source
    from .turned_sheet import feature_rows

    sheet = report["drawing"]
    if sheet["status"] != "review_only" or old_plan["status"] != "offline_replayed":
        raise ValueError("revision_replay_required")
    prior = previous.purchase
    code = prior.drawing.part_no
    if (prior.revision == evidence.revision or prior.drawing.title != info.title
            or _family(code, prior.revision) != _family(info.part_no, evidence.revision)):
        raise ValueError("revision_family_mismatch")
    lines = _purchase_lines(prior, old_pdf, prior.drawing, previous.source)
    if not evidence.notes or any(not n.isprintable() or not 1 <= len(n.strip()) <= 35
                                 or lines.count(n) != 1 for n in previous.notes):
        raise ValueError("revision_notes_unverified")
    current_lines = _purchase_lines(evidence, pdf, info, source)
    checks = _phrase_checks(previous.check_phrases, previous.notes, current_lines)
    old_rows = list(feature_rows(old_plan["profiles"]))
    thread = evidence.external_thread
    matches = _matches(_THREAD, lines, thread.diameter_mm)
    if (len(matches) != 1 or float(matches[0][2]) != thread.pitch_mm
            or sum(r[0] == "外圆" and r[5] == r[6] == thread.diameter_mm for r in old_rows) != 1):
        raise ValueError("revision_thread_unverified")
    for key in ("x_start_mm", "axis_y_mm", "axis_z_mm"):
        if not math.isclose(old_report["shaft"][key], report["shaft"][key], rel_tol=0, abs_tol=1e-6):
            raise ValueError("revision_datum_mismatch")
    old, old_pose, old_sha = _placed_source(previous.source, old_data)
    new, new_pose, new_sha = _placed_source(source, data)
    before, after = _summary(old_rows), _summary(sheet["rows"])
    link = ((sheet.get("mating_fit") or {}).get("insertion", {}).get("neighbor", {})
            .get("thread_companion", {}))
    extra = {}
    if previous.overtravel_mm:
        from .learn.revision_trials import revision_trials

        if not link or not neighbor or not plan:
            raise ValueError("revision_trials_require_thread_companion")
        extra["axial_trials"] = revision_trials(sorted(set(previous.overtravel_mm)), neighbor, sheet, plan,
                                                old, new, evidence.mating_land.insertion_profile,
                                                sheet["mating_fit"].get("hollow_insert"))
    return dict(status="review_required", production_release=False, substitution_verified=False, **extra,
                alignment_basis=previous.alignment_basis, volume=_delta(old, new),
                length_change_mm=round(after["length_mm"]-before["length_mm"], 6),
                previous=dict(part_no=code, step_sha256=old_sha, pdf_sha256=prior.expected_sha256,
                              material=prior.material, matrix=old_pose, notes=previous.notes, **before),
                current=dict(part_no=info.part_no, step_sha256=new_sha, pdf_sha256=evidence.expected_sha256,
                             material=evidence.material, matrix=new_pose, notes=evidence.notes, **after),
                previous_notes_not_selected_now=sorted(set(previous.notes)-set(evidence.notes)),
                companion_references_previous=code in link.get("referenced_parts", []),
                phrase_checks=checks, nominal_thread=thread.model_dump())
