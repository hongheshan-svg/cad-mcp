"""Suggest a repair only when an ordinate has a unique, independently dimensioned circular target."""
from __future__ import annotations

import math

from .edit import ReattachOrdinate

_EPS = .002


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=_EPS)


def _nominal(row):
    text = (row.get("print_nominal") or {}).get("text")
    if not text or not row.get("nominal"):
        return False
    try:
        return _near(float(text.replace(",", ".").replace("−", "-")), row["value_mm"])
    except ValueError:
        return False


def _candidate(view, row):
    if row.get("dangling") is not True:
        return {"status": "attachment_unverified"}
    axis = row.get("axis")
    refs = row.get("references_mm") or []
    scale = row.get("scale")
    if (not view.get("configuration") or axis not in ("x", "y") or not row.get("annotation_id")
            or not _nominal(row) or not math.isfinite(row["value_mm"]) or row["value_mm"] <= _EPS
            or not scale or not math.isfinite(scale) or scale <= 0 or len(refs) < 2
            or not all(len(p) == 2 and all(map(math.isfinite, p)) for p in refs[:2])
            or math.dist(*refs[:2]) > _EPS):
        return {"status": "witness_unverified"}
    idx = 0 if axis == "x" else 1
    witness = refs[0]
    group = [d for d in view["dimensions"] if d.get("kind") == "ordinate" and d.get("axis") == axis]
    zeros = [d for d in group if _near(d["value_mm"], 0)]
    if len(zeros) != 1:
        return {"status": "datum_unverified"}
    zero, = zeros
    points = zero.get("references_mm") or []
    if (not zero.get("associative") or zero.get("dangling") is not False or not _nominal(zero)
            or not zero.get("annotation_id") or zero["annotation_id"] == row["annotation_id"]
            or zero.get("scale") != scale or len(points) < 2 or any(len(p) != 2 for p in points[:2])
            or not _near(points[0][idx], points[1][idx])
            or not _near(abs(witness[idx] - points[0][idx]) / scale, row["value_mm"])):
        return {"status": "datum_unverified"}
    if view.get("repair_circles") is None:
        return {"status": "geometry_unavailable"}
    circles = [edge for edge in view["repair_circles"]
               if math.dist(edge["center_on_sheet_mm"], witness) <= _EPS]
    if len(circles) != 1:
        return {"status": "ambiguous_circle" if circles else "no_matching_circle", "matches": len(circles)}
    circle, = circles
    diameters = [d for d in view["dimensions"] if d.get("kind") == "diameter" and d.get("associative")
                 and _near(d["value_mm"], circle["diameter_mm"])
                 and any(math.dist(c, circle["center_mm"]) <= _EPS for c in d.get("attached_centers_mm", []))]
    if not diameters:
        return {"status": "diameter_unverified"}
    edit = ReattachOrdinate(sheet=view["sheet"], view=view["view"], name=row["annotation_id"],
                            datum=zero["annotation_id"], value_mm=round(row["value_mm"], 8),
                            center_mm=circle["center_mm"], diameter_mm=round(circle["diameter_mm"], 8),
                            expected_projection={"axis": axis, "configuration": view["configuration"],
                                                 "datum_mm": points[0][idx], "center_on_sheet_mm": witness})
    return {"status": "candidate", "edit": edit.model_dump(mode="json"),
            "diameter_dimensions": [d["name"] for d in diameters]}


def ordinate_review(layout):
    """Keep missing attachment evidence distinct from an actual dangling annotation."""
    return [{"sheet": v["sheet"], "view": v["view"], "model": v["model"], "name": d["name"], **_candidate(v, d)}
            for v in layout["views"] for d in v["dimensions"]
            if d.get("kind") == "ordinate" and (d.get("dangling") or not d.get("associative"))]
