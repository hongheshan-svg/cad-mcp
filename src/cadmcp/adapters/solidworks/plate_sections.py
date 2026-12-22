"""Check full, straight section lines on a channel plate against its top projection."""
from __future__ import annotations

import math

from .executor import MM, OpFailed
from .part_drawing_geometry import project_model_points_mm


def planned(plan, ops):
    commands = {op.args["view"]: op.args for op in ops if op.op == "section_cut"}
    lines = {}
    for cut in plan.sections:
        if (cut.view not in commands or cut.view not in ("front", "left") or cut.parent != "top"
                or cut.kind != "full" or len(cut.path) != 1 or len(cut.cut_points) != 2):
            continue
        low, high, at = cut.path[0]
        fixed = 1 if cut.view == "front" else 0
        span = [(end, at, cut.bbox.zmax) if fixed else (at, end, cut.bbox.zmax) for end in (low, high)]
        lines[cut.view] = dict(label=cut.label, fixed=fixed, span_mm=span,
                               sheet_mm=commands[cut.view]["points"][0][fixed])
    return lines


def _read(ex, view, parent, plan):
    label = plan["label"]
    section = ex._qi(view.GetSection(), "DrSection")
    if (section is None or section.GetLabel() != label or section.GetPartialSection()
            or section.GetDisplayOnlySurfaceCut()
            or ex._qi(section.GetView(), "View").Name != parent.Name
            or ex._qi(section.GetSectionView(), "View").Name != view.Name):
        raise OpFailed(f"section {label}: wrong full section, label or owning view")
    # IDrSection.GetLineInfo has six values per segment, unlike the view-wide
    # array with arrow and style data. A display standard can split the line.
    raw = tuple(section.GetLineInfo() or ())
    if not raw or len(raw) % 6 or not all(map(math.isfinite, raw)):
        raise OpFailed(f"section {label}: invalid native cut line coordinates")
    points = [(raw[i] / MM, raw[i+1] / MM) for i in range(0, len(raw), 3)]
    projected = project_model_points_mm(ex, parent, plan["span_mm"])
    fixed, along = plan["fixed"], 1 - plan["fixed"]
    # Section creation rounds sheet points to 0.001 mm. Compare the cut both
    # to those positions and to the actual view's projection of the stock.
    tol = .001
    if (not all(math.isfinite(v) for point in projected for v in point)
            or not all(abs(p[fixed] - plan["sheet_mm"]) <= tol for p in points)
            or not all(abs(p[fixed] - q[fixed]) <= tol for p in points for q in projected)
            or any(abs(a[along] - b[along]) < 1e-8 for a, b in zip(points[::2], points[1::2]))):
        raise OpFailed(f"section {label}: offset or skewed cut line")
    low, high = sorted(p[along] for p in projected)
    if (high - low <= tol or min(p[along] for p in points) > low + tol
            or max(p[along] for p in points) < high - tol):
        raise OpFailed(f"section {label}: line does not span the full projected plate")
    return dict(label=label, points_mm=points, projected_mm=projected,
                reversed=bool(section.GetReversedCutDirection()))


def verify(ex, views, sections, plans):
    by_name = {v.Name: v for v in views}
    result = {}
    for role, plan in plans.items():
        binding = sections[role]
        try:
            result[role] = _read(ex, by_name[binding["name"]], by_name[binding["parent_name"]], plan)
        except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)) as exc:
            raise OpFailed(f"section {plan['label']}: cannot read native cut line") from exc
    return result
