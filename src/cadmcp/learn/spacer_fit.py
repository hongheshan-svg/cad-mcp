"""Straight open-ended groove on the moving plate, in drive coordinates."""
import base64
import hashlib
import math

from ..jaw_pickup import _planes
from ..traverse_trial import _contacts, _walls
from ..twin_guide import EPS, fit_widths
from .step_pair import _bounds, _common, _require_solid, _volume, _volume_center


def _box(lo, hi):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Solid()


def _bores(plate):
    return sorted((axis, *wall) for axis in range(3) for wall in _walls(plate, axis))


def _gap(box, bore):
    """Lower bound to a closed cylindrical bore, including both flat ends."""
    axis, u, v, diameter, start, end = bore
    lo, hi = box
    lateral = [i for i in range(3) if i != axis]
    radial = math.hypot(*(max(0., lo[i]-c, c-hi[i]) for i, c in zip(lateral, (u, v), strict=True)))
    return math.hypot(max(0., radial-diameter/2), max(0., start-hi[axis], lo[axis]-end))


def _seat_limits(plate, level):
    faces = list(_planes(plate, -1, level))
    if len(faces) != 1:
        raise ValueError("expected one planar groove seat")
    lo, hi = _bounds(faces[0])
    a, b = _bounds(plate)
    if (min(lo[0]-a[0], b[0]-hi[0], level-a[1]) <= EPS or
            max(abs(lo[2]-a[2]), abs(hi[2]-b[2])) > EPS):
        raise ValueError("require an open-ended recessed groove with two flanks")
    return [lo[0], hi[0]]


def flank_contacts(plate, units):
    """Check actual opposed face patches, not just the distance between bounds."""
    contacts = []
    for name, solid in units.items():
        lo, hi = _bounds(solid)
        for side, x, left, right in (("minus_x", lo[0], plate, solid), ("plus_x", hi[0], solid, plate)):
            area = _contacts(left, right, x)
            if area > EPS:
                contacts.append(dict(component=name, side=side, plane_x_mm=x, area_mm2=area))
    return contacts


def _cut(plate, tool):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
    from ..jaw_fit import _each

    op = BRepAlgoAPI_Cut(BRepBuilderAPI_Copy(plate).Shape(), tool)
    if not op.IsDone():
        raise ValueError("groove trial cut failed")
    op.SimplifyResult(True, True)
    solids = list(_each(op.Shape(), TopAbs_SOLID))
    if len(solids) != 1:
        raise ValueError("groove trial would separate plate")
    return _require_solid(solids[0])


def fit_groove(q, prior, plate, x, level):
    lo, hi = _bounds(plate)
    walls = _seat_limits(plate, level)
    fit = q.spacer_fit
    report = fit_widths(q, prior, [v-x for v in walls])
    depth = level-lo[1]
    report.update(depth_mm=depth, strategy=fit.strategy, original_volume_mm3=_volume(plate), cut_applied=False,
                  reference_x_mm=x, floor_y_mm=level, span_z_mm=[lo[2], hi[2]])
    if depth >= q.spacer_thickness_mm-EPS:
        report["issues"].append("adapter_above_groove_lip")
    if report["issues"]:
        return report, None

    def tool(a, b):
        return _box((a, lo[1]-1., lo[2]-1.), (b, level, hi[2]+1.))

    if _common(plate, tool(*walls)) > EPS:
        raise ValueError("groove includes an obstruction or raised land")
    bores = _bores(plate)
    target = [v+x for v in report["groove_after_mm"]]
    strips, flanks = [], []
    for a, b in zip(walls, target, strict=True):
        if abs(a-b) > EPS:
            strips.append(((min(a, b), lo[1], lo[2]), (max(a, b), level, hi[2])))
            flanks.append(((b, lo[1], lo[2]), (b, level, hi[2])))
    report["full_bores_checked"] = len(bores)
    if strips and bores:
        cut_gap, nearest = min((_gap(strip, bore), bore) for strip in strips for bore in bores)
        final_gap, bore = min((_gap(wall, bore), bore) for wall in flanks for bore in bores)
        report.update(nearest_bore_mm=bore, flank_bore_gap_mm=final_gap, cut_bore_gap_mm=cut_gap,
                      nearest_cut_bore_mm=nearest, recut_gap_passed=cut_gap >= fit.min_bore_gap_mm-EPS)
        if not report["recut_gap_passed"] and fit.strategy == "recut":
            report["issues"].append("groove_near_existing_bore")
        if final_gap < fit.min_bore_gap_mm-EPS:
            report["issues"].append("finished_flank_near_bore")
        if report["issues"]:
            return report, None
    envelope = tool(*target)
    removed = _common(plate, envelope)
    revised = _cut(plate, envelope) if strips else plate
    if strips and removed <= EPS:
        raise ValueError("no stock at the proposed cut")
    if (abs(_volume(plate)-removed-_volume(revised)) > EPS or _common(revised, envelope) > EPS
            or math.dist(_seat_limits(revised, level), target) > EPS or _bores(revised) != bores):
        raise ValueError("groove readback differs from trial or altered existing bores")
    volume, center = _volume_center(revised)
    report.update(cut_applied=bool(strips), removed_mm3=removed, revised_volume_mm3=volume,
                  revised_center_mm=center, frame="drive", source_modified=False)
    return report, revised


def export_groove(report, plate):
    from .bench_export import _roundtrip

    reopened, data = _roundtrip({"Plate": plate})
    again = reopened["Plate"]
    x = report["reference_x_mm"]
    measured = [w-x for w in _seat_limits(again, report["floor_y_mm"])]
    if math.dist(measured, report["groove_after_mm"]) > EPS or _bores(again) != _bores(plate):
        raise ValueError("exported groove or bore pattern changed")
    report.update(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"))
