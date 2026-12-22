"""Leave local lands on a new, thicker moving plate at the original block datum."""
import base64
import hashlib
import math

from ..jaw_contact import _patch
from ..jaw_pickup import _planes
from .spacer_fit import _bores, _box, _gap, _seat_limits, flank_contacts
from .step_pair import _bounds, _common, _require_solid, _volume
from .step_scene import EPS
from .translation import check_translation


def _join(plate, pad):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
    from OCP.TopAbs import TopAbs_SOLID

    from ..jaw_fit import _each

    op = BRepAlgoAPI_Fuse(BRepBuilderAPI_Copy(plate).Shape(), pad)
    if not op.IsDone():
        raise ValueError("shoulder union failed")
    op.SimplifyResult(True, True)
    solids = list(_each(op.Shape(), TopAbs_SOLID))
    if len(solids) != 1:
        raise ValueError("shoulder must be integral with plate")
    return _require_solid(solids[0])


def _seat_area(plate, block, level):
    return _patch(list(_planes(plate, -1, level)), list(_planes(block, 1, level)))["area_mm2"]


def trial_shoulder(q, plate, blocks, fixed, travel, *, stop_check):
    """Compare against the original rail/block pair, independently of any refit."""
    units = {f"block{i}": s for i, s in enumerate(blocks)}
    before = flank_contacts(plate, units)
    if len(before) != len(units) or {c["component"] for c in before} != set(units) or len(
            {c["side"] for c in before}) != 1:
        raise ValueError("require one common contacting flank for all blocks")
    level = _bounds(blocks[0])[1][1]
    walls = _seat_limits(plate, level)
    side = before[0]["side"]
    x = walls[int(side == "plus_x")]
    low, high = _bounds(plate)
    depth = level-low[1]
    lift = q.height_mm-depth
    if lift <= EPS:
        raise ValueError("trial shoulder must exceed present groove depth")
    x0, x1 = sorted([x, x+(q.pad_width_mm if side == "plus_x" else -q.pad_width_mm)])
    pads, rows, issues = {}, [], []
    footprint = q.pad_length_mm*q.pad_width_mm
    report = dict(basis=q.basis, frame="drive", strategy="new_integral_plate", source_modified=False,
                  initial_depth_mm=depth, height_mm=q.height_mm, side=side, plane_x_mm=x,
                  finished_envelope_mm=high[1]-low[1]+lift, blocks=rows, issues=issues,
                  scope="added_stock_vs_rail_and_stop_group", clearance_mm=q.clearance_mm,
                  root_radius_verified=False, load_verified=False, motion_authorized=False,
                  purchase_authorized=False, production_release=False)
    bores = _bores(plate)
    report.update(full_bores_checked=len(bores), min_bore_gap_mm=q.min_bore_gap_mm)
    for c in before:
        k = c["component"]
        block = units[k]
        a, b = _bounds(block)
        seat = _seat_area(plate, block, level)
        if abs(c["plane_x_mm"]-x) > EPS or seat <= EPS or abs(b[1]-level) > EPS:
            raise ValueError("block does not locate against the groove seat and wall")
        mid = (a[2]+b[2])/2
        z0, z1 = mid-q.pad_length_mm/2, mid+q.pad_length_mm/2
        if any(min(z1, r["hi_mm"][2])-max(z0, r["lo_mm"][2]) >= -EPS for r in rows):
            raise ValueError("shoulder pads must be separate")
        lo, hi = (x0, level-q.height_mm, z0), (x1, low[1], z1)
        pads[k] = pad = _box(lo, hi)
        support = _seat_area(plate, pad, low[1])
        rows.append(dict(component=k, lo_mm=lo, hi_mm=hi, seat_mm2=seat, before_mm2=c["area_mm2"],
                         supported_mm2=support, footprint_mm2=footprint))
        if support <= EPS or abs(support-footprint) > EPS:
            issues.append(f"{k}_unsupported_footprint")
        if bores:
            gap, bore = min((_gap((lo, hi), b), b) for b in bores)
            rows[-1].update(bore_gap_mm=gap, nearest_bore_mm=bore)
            if gap <= EPS or gap < q.min_bore_gap_mm-EPS:
                issues.append(f"{k}_near_existing_bore")
                # Every narrower pad shares the locating face. The distance to
                # any bore is monotone as we extend stock away from that face.
                left, right = 0., q.pad_width_mm
                for _ in range(42):
                    w = (left+right)/2
                    i, j = (x, x+w) if side == "plus_x" else (x-w, x)
                    box = ((i, lo[1], z0), (j, hi[1], z1))
                    if all((d := _gap(box, b)) > EPS and d >= q.min_bore_gap_mm for b in bores):
                        left = w
                    else:
                        right = w
                rows[-1]["bore_only_width_mm"] = left
    if issues:
        return report

    path = check_translation(pads, fixed, [(0., 0., t) for t in travel], q.clearance_mm, 256)
    report["added_stock_path"] = path
    if path["status"] != "clear":
        issues.append("added_stock_clearance_unverified")
        return report
    revised = plate
    for pad in pads.values():
        revised = _join(revised, pad)
    added = len(pads)*footprint*lift
    volume = _volume(plate)+added

    def verify(body):
        if (abs(_volume(body)-volume) > EPS or _bores(body) != bores or
                math.dist(walls, _seat_limits(body, level)) > EPS):
            raise ValueError("shoulder changed plate volume, groove or bores unexpectedly")
        contacts = flank_contacts(body, units)
        if len(contacts) != len(rows):
            raise ValueError("changed number of flank contacts")
        for row, c in zip(rows, contacts, strict=True):
            block = units[row["component"]]
            area = c["area_mm2"]
            if (c["component"] != row["component"] or c["side"] != side or
                    abs(row["seat_mm2"]-_seat_area(body, block, level)) > EPS or _common(block, body) > EPS or
                    area <= row["before_mm2"]+EPS or abs(area-row.get("after_mm2", area)) > EPS):
                raise ValueError("shoulder must gain flank area without changing block fit")
            row["after_mm2"] = area
        report["stop"] = stop_check(body)

    verify(revised)
    report.update(added_mm3=added, revised_volume_mm3=volume)
    if q.design:
        from .shoulder_model import verify_design

        report["design"] = verify_design(q, report, plate, revised)
    if q.export_step:
        from .bench_export import _roundtrip

        reopened, data = _roundtrip({"Plate": revised})
        verify(reopened["Plate"])
        report.update(sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"))
    return report
