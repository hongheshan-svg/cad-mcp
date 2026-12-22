"""Trace reverse counterbore annotations without assuming the drawing's view direction."""
from contextlib import closing
import math

from ..pdf_delivery import _PDFIUM_LOCK
from .production_titles import title_block_hint
from .purchase_leaders import _target
from .purchase_plate import purchase_callouts, purchase_title
from .step_shoulders import measure_step_shoulders
from .thread_symbols import _views, sheet_circles


def _sites(report):
    if report["source_solid_count"] != 1 or not 3 <= len(report["candidates"]) <= 128:
        raise ValueError("expected one solid with 3 to 128 counterbore candidates")
    low, high = report["frame"]["observed_bounds_mm"][2]
    sites = []
    for row in report["candidates"]:
        entry, = row["entries_mm"]
        exit_, = row["exits_mm"]
        shoulder = row["shoulder_mm"]
        depth, = row["observed_depths_mm"]
        forward = entry[2] > exit_[2]
        if (max(math.dist(entry[:2], pt[:2]) for pt in (exit_, shoulder)) > 1e-5
                or math.dist(sorted((entry[2], exit_[2])), (low, high)) > 1e-5
                or not low < shoulder[2] < high or abs(abs(entry[2]-shoulder[2])-depth) > 1e-5
                or any(math.dist(entry[:2], s["xy_mm"]) < 1e-5 for s in sites)):
            raise ValueError("expected distinct full-thickness Z counterbores")
        sites.append(dict(group="positive_z" if forward else "negative_z", index=row["shoulder_face"], entry_mm=entry,
                          xy_mm=entry[:2], drill_mm=row["bore_diameter_mm"],
                          recess_mm=(row["seat_diameter_mm"], depth)))
    return sites


def compare_faces(report, rings, seats):
    """Consider both front/back projections, with STEP X right. Never select by annotations."""
    sites = _sites(report)
    result = dict(status="hold", production_release=False, face_verified=False, placement_verified=False,
                  counterbore_count=len(sites), views=[], unresolved=[], callouts=seats)
    if sum(item["count"] for item in seats) != len(sites):
        result["unresolved"].append("callout_count_mismatch")
    if not seats or not rings or len(seats) > 64 or len(rings) > 512:
        result["unresolved"].append("missing_or_excessive_callouts_or_circles")
        return result
    for direction, sign in (("positive_z", 1), ("negative_z", -1)):
        projected = [dict(s, xy_mm=(s["xy_mm"][0], sign*s["xy_mm"][1])) for s in sites]
        options = _views(projected, rings)
        view = next(options, None)
        if view is None or next(options, None) is not None:
            result["unresolved"].append(direction + "_missing_or_ambiguous")
            continue
        scale, origin, matched = view
        locations = [dict(shoulder_face=s["index"], entry_mm=s["entry_mm"], sheet_xy_mm=rings[k]["center_mm"],
                          bore_mm=s["drill_mm"], seat_mm=s["recess_mm"][0], depth_mm=s["recess_mm"][1])
                     for k, s in matched.items()]
        rows = []
        for index, item in enumerate(seats):
            row = dict(callout=index, status="unresolved")
            rows.append(row)
            if "leader" not in item:
                continue
            hit = _target(item["leader"], rings, matched, scale, item, {})
            if not hit:
                continue
            side = hit["group"]
            rev = side != direction
            status = hit["status"]
            if status == "candidate_match":
                if item.get("face_mark") == "反面":
                    status = "reverse_candidate" if rev else "reverse_conflict"
                else:
                    status = "face_unmarked"
            row.update(status=status, entry_side=side, shoulder_face=hit["index"],
                       projected_xy_mm=hit["xy_mm"], sheet_xy_mm=hit["sheet_xy_mm"],
                       entry_relative_to_view="far" if rev else "near")
        result["views"].append(dict(view_from=direction, scale=scale, origin_mm=origin,
                                    locations=locations, targets=rows))
    return result


def review_seat_faces(data, pdf, stem):
    import pypdfium2 as pdfium

    report = measure_step_shoulders(data)
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(pdf)) as doc:
        if len(doc) != 1:
            raise ValueError("expected a single drawing sheet")
        with closing(doc[0]) as page, closing(page.get_textpage()) as text:
            title = purchase_title(page, text, stem)
            if not title or page.get_rotation():
                raise ValueError("expected an unrotated A4 purchase drawing with matching title" + title_block_hint())
            anchors = []
            seats, _ = purchase_callouts(text, anchors=anchors)
            rings = sheet_circles(page, anchors)
    return dict(title=title, **compare_faces(report, rings, seats))
