"""Local geometric learning in a common process frame. Never grants design approval."""
from .step_pair import _bounds, _overlap, _volume
from .step_sections import _compare_solid


def slice_x(body, start, end):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    lo, hi = _bounds(body)
    if start >= hi[0] or end <= lo[0]:
        return None
    block = BRepPrimAPI_MakeBox(gp_Pnt(start, lo[1]-1, lo[2]-1),
                               gp_Pnt(end, hi[1]+1, hi[2]+1)).Shape()
    volume, piece = _overlap(body, block)
    if volume <= 0 or volume > _volume(body) + 1e-6:
        raise ValueError("inconsistent product slice")
    return piece


def _comparison(prior, piece):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    diff = _compare_solid(prior, piece)
    # Tiny apparent changes can be an integration artefact. Empty differences
    # alone cannot override a contradictory common volume in either direction.
    if max(diff["source_only_mm3"], diff["rebuilt_only_mm3"]) <= max(.01, diff["numerical_epsilon_mm3"]):
        for a, b, key in ((prior, piece, "source_only_mm3"), (piece, prior, "rebuilt_only_mm3")):
            op = BRepAlgoAPI_Cut(a, b)
            if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
                raise ValueError("invalid directional difference")
            material = TopExp_Explorer(op.Shape(), TopAbs_SOLID).More()
            if material != (diff[key] > diff["numerical_epsilon_mm3"]):
                raise ValueError("directional difference conflicts with common volume")
        diff["directional_cuts_checked"] = True
    return diff


def plan_bands(bodies, variants, cuts, *, refinement=0):
    left = min(_bounds(b)[0][0] for b in bodies)-1
    right = max(_bounds(b)[1][0] for b in bodies)+1
    if not left+1 < cuts[0] or not cuts[-1] < right-1:
        raise ValueError("learning cuts must lie inside the combined product span")
    result, splits = [], []

    def compare(start, end, remaining):
        owners, rows = [], []
        for index, (body, variant) in enumerate(zip(bodies, variants, strict=True)):
            row = dict(name=variant.name, action="verify_input", comparisons=[])
            rows.append(row)
            try:
                piece = slice_x(body, start, end)
                row["volume_mm3"] = _volume(piece) if piece is not None else 0.
                for name, prior in owners:
                    if prior is None or piece is None:
                        diff = dict(matched=prior is piece)
                    else:
                        diff = _comparison(prior, piece)
                    row["comparisons"].append(dict(reference=name, **diff))
                    if diff["matched"]:
                        row.update(action="reuse", reference=name)
                        break
                else:
                    row.update(action="study" if index else "baseline")
                    owners.append((variant.name, piece))
            except (ValueError, RuntimeError) as exc:
                row["issue"] = str(exc)
        errors = {row["name"]: row["issue"] for row in rows if row.get("issue")}
        if errors and remaining and len(splits) < 12 and end-start > 1e-5:
            # Always re-cut original solids. Never intersect the invalid parent.
            mid = (start+end)/2
            splits.append(dict(x_mm=[start, end], split_x_mm=mid, issues=errors))
            compare(start, mid, remaining-1)
            compare(mid, end, remaining-1)
        else:
            result.append(dict(x_mm=[start, end], items=rows))

    for start, end in zip([left, *cuts], [*cuts, right], strict=True):
        compare(start, end, refinement)
    return dict(scope="nominal_material_in_registered_x_bands_only", bands=result,
                splits=splits, design_checks_required=True, production_release=False)
