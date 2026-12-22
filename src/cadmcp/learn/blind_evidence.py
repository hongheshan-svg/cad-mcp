"""Compare blind pilot geometry, printed candidates and saved wizard fields independently."""
from collections import Counter
from contextlib import closing
from itertools import permutations, product
import math
import re

from ..ir.assembly_resolve import apply
from ..pdf_delivery import _PDFIUM_LOCK
from .production_titles import title_block_hint
from .purchase_plate import _NUM, _stacked, purchase_title

_EPS = 1e-5
_NOTE = re.compile(
    rf"(?m)^[ \t]*(?P<top>(?P<count>[1-9]\d{{0,2}})[ \t]*[xX×][ \t]*[ΦØ⌀]?[ \t]*"
    rf"(?P<pilot>{_NUM})[ \t]+(?P<straight>{_NUM}))[ \t]*\r?\n"
    rf"[ \t]*(?P<bottom>M(?P<major>{_NUM})[ \t]*-[ \t]*(?P<grade>\dH)[ \t]+(?P<depth>{_NUM}))[ \t]*\r?$")


def blind_notes(text):
    n = text.count_chars()
    if not 0 < n <= 100_000:
        return []
    raw = text.get_text_range(0, n)
    if len(raw) != n or raw.count("技术要求") != 1:
        return []
    result = []
    for match in _NOTE.finditer(raw.split("技术要求")[0]):
        pilot, straight, major, depth = (float(match[k]) for k in ("pilot", "straight", "major", "depth"))
        if 0 < pilot < major and 0 < depth <= straight and _stacked(text, match):
            result.append(dict(quantity=int(match["count"]), size=f"M{major:g}", pilot_mm=pilot,
                               straight_mm=straight, grade=match["grade"], thread_mm=depth,
                               text=[match["top"], match["bottom"]]))
    return result


def read_sheet(data, stem):
    import pypdfium2 as pdf

    try:
        with _PDFIUM_LOCK, closing(pdf.PdfDocument(data)) as document:
            if len(document) != 1:
                raise ValueError("expected one companion sheet")
            with closing(document[0]) as page, closing(page.get_textpage()) as text:
                title = purchase_title(page, text, stem)
                if not title:
                    raise ValueError("unrecognized A4 purchase title" + title_block_hint())
                return title, blind_notes(text)
    except pdf.PdfiumError as exc:
        raise ValueError("cannot read purchase sheet") from exc


def _center(pts):
    return [math.fsum(col)/len(pts) for col in zip(*pts)]


def _poses(sites, pilots):
    """Enumerate proper signed axis permutations without using the stated tap depths."""
    if len(sites) != len(pilots):
        return
    a = _center([inst.xyz for _, inst in sites])
    b = _center([p["rim_center_mm"] for p in pilots])
    for axes in permutations(range(3)):
        parity = 1 if axes in ((0, 1, 2), (1, 2, 0), (2, 0, 1)) else -1
        for signs in product((-1, 1), repeat=3):
            if math.prod(signs) != parity:
                continue
            pose = [[s*int(k == j) for k in range(3)]+[b[i]-s*a[j]]
                    for i, (s, j) in enumerate(zip(signs, axes))]
            mapping = []
            for h, inst in sites:
                pt = apply(pose, inst.xyz)
                axis = [-s*inst.normal[j] for j, s in zip(axes, signs)]
                hits = [i for i, p in enumerate(pilots) if math.dist(pt, p["rim_center_mm"]) <= _EPS
                        and math.dist(axis, p["inward"]) <= _EPS
                        and abs(h.drill-p["pilot_diameter_mm"]) <= _EPS
                        and abs(h.depth-p["straight_depth_mm"]) <= _EPS
                        and abs(h.depth+h.drill_point_depth-p["total_depth_mm"]) <= _EPS]
                if len(hits) != 1 or hits[0] in mapping:
                    break
                mapping.append(hits[0])
            else:
                yield dict(step_from_model_mm=pose, pilot_indices=mapping)


def _mm(row, field):
    value = row.get(field)
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 10:
        raise ValueError("invalid wizard length in metres")
    return round(value*1000, 6)


def _wizard(row):
    if not isinstance(row, dict):
        raise ValueError("expected a wizard feature")
    size, grade = row.get("FastenerSize"), row.get("ThreadClass")
    if not isinstance(size, str) or not isinstance(grade, (str, type(None))):
        raise ValueError("invalid wizard size or class")
    return dict(size=size, grade=grade, pilot_mm=_mm(row, "TapDrillDiameter"),
                major_mm=_mm(row, "ThreadDiameter"), thread_mm=_mm(row, "ThreadDepth"),
                straight_mm=_mm(row, "TapDrillDepth"))


def compare_blind(part, step, title, notes, snapshot):
    if (not isinstance(snapshot, dict) or snapshot.get("code") != part.part_no
            or title["code"] != part.part_no or not isinstance(snapshot.get("features"), list)
            or len(snapshot["features"]) > 512):
        raise ValueError("expected matching part, title and wizard snapshot identity")
    if step["source_solid_count"] != 1:
        raise ValueError("expected a single STEP solid")
    sites = [(h, inst) for h in part.holes if not h.through for inst in h.instances]
    if not 1 <= len(sites) <= 256 or any(h.type != "tapped" or not h.drill_point_depth
                                       or h.slot or h.csink for h, _ in sites):
        raise ValueError("expected 1 to 256 blind tapped sites with explicit drill tips")
    pilots = step["blind_pilots"]
    poses = list(_poses(sites, pilots))
    issues = ["wizard_placement_unverified", "drawing_leaders_unverified", "snapshot_model_link_unverified"]
    if not poses:
        issues.append("pilot_geometry_mismatch")
    elif len(poses) > 1:
        issues.append("multiple_geometry_poses")
    if not title["model"]:
        issues.append("blank_model_field")
    if title["material"] != part.material:
        issues.append("material_mismatch")
    wizard = [_wizard(row) for row in snapshot["features"]]
    expected = Counter((h.size_label, h.drill, h.depth, h.thread_depth, "6H") for h, _ in sites)
    nominal = {h.size_label: h.nominal for h, _ in sites}
    printed = Counter()
    for row in notes:
        printed[row["size"], row["pilot_mm"], row["straight_mm"], row["thread_mm"], row["grade"]] += row["quantity"]
    if not printed:
        issues.append("no_supported_printed_thread_note")
    elif expected != printed:
        issues.append("printed_group_mismatch")
    groups = []
    for (size, pilot, straight, depth, grade), count in expected.items():
        candidates = [i for i, w in enumerate(wizard) if w["size"] == size
                      and w["pilot_mm"] == pilot and w["thread_mm"] == depth
                      and w["major_mm"] == nominal[size]
                      and w["straight_mm"] in (None, 0, straight)]
        if not candidates:
            issues.append("wizard_dimensions_unmatched")
        if any(wizard[i]["straight_mm"] in (None, 0) for i in candidates):
            issues.append("wizard_pilot_depth_unconfirmed")
        if any(wizard[i]["grade"] != grade for i in candidates):
            issues.append("wizard_thread_class_unresolved")
        groups.append(dict(size=size, pilot_mm=pilot, straight_mm=straight, thread_mm=depth,
                           trial_grade=grade, quantity=count, wizard_candidates=candidates,
                           printed_quantity=printed[size, pilot, straight, depth, grade]))
    if len({i for g in groups for i in g["wizard_candidates"]}) != len(wizard):
        issues.append("unmatched_wizard_features")
    if any(len(g["wizard_candidates"]) > 1 for g in groups):
        issues.append("multiple_wizard_candidates")
    stock = {}
    for key, trial in (("volume", part.volume_mm3), ("mass_kg", part.mass_kg)):
        value = snapshot.get(key)
        if value is None or trial is None:
            continue
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError("invalid saved physical property")
        stock[key] = dict(snapshot=value, trial=trial)
        if not math.isclose(value, trial, rel_tol=1e-6, abs_tol=1e-6):
            issues.append("snapshot_"+key+"_differs")
    return dict(status="hold", production_release=False, drawing_verified=False, native_executed=False,
                physical_properties=stock,
                issues=sorted(set(issues)), title=title, printed=notes, wizard=wizard, groups=groups,
                sites=[dict(group=h.name, index=i.index, xyz_mm=i.xyz, size=h.size_label,
                            thread_mm=h.thread_depth, straight_mm=h.depth) for h, i in sites],
                geometry_poses=poses, pilots=pilots, thread_confirmed=False)
