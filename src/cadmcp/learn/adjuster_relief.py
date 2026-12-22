"""Measure the head, cut from one free edge and check the whole axial sweep."""
import base64
import hashlib
import math

from ..drawing_scope import spec_digest
from ..selection_order import screening_only
from ..step_change import StepChange
from .bench_export import _roundtrip
from .slot_bridge import _box
from .socket_cap import measure_socket_cap
from .step_change import _difference, _replay
from .step_pair import _bounds, _common, _mounted, _read, _volume
from .translation import _gap

_EPS = 1e-6


def _envelope(screw, travel):
    from .step_access import _cylinder

    m = measure_socket_cap(screw)
    frame = m["frame"]
    if math.dist(frame[2][:3], (0, -1, 0)) > 1e-10:
        raise ValueError("screw must point along board -Y")
    x, y, z = (-sum(row[j]*row[3] for row in frame) for j in range(3))
    r, d = m["head_diameter_mm"]/2, m["shank_mm"]/2
    h, length = m["head_height_mm"], m["length_mm"]
    if z >= 0 or y >= 0:
        raise ValueError("expected head below the board and shoulder inside the open edge")
    head = _cylinder((x, 0, z), (0, 1, 0), r, y, y+h+travel)
    rod = _cylinder((x, 0, z), (0, 1, 0), d, y-length, y+travel)
    return m, (x, y, z), head, rod


def _witnesses(body, board, gap):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    d = BRepExtrema_DistShapeShape(body, board)
    if not d.IsDone() or not d.NbSolution() or abs(d.Value()-gap) > _EPS:
        raise ValueError("cannot reproduce swept clearance")
    pairs = []
    for i in range(1, min(16, d.NbSolution())+1):
        a, b = d.PointOnShape1(i).Coord(), d.PointOnShape2(i).Coord()
        if not math.isclose(math.dist(a, b), gap, abs_tol=_EPS):
            raise ValueError("inconsistent closest points")
        pairs.append(dict(envelope_mm=a, board_mm=b))
    return pairs


def _option(q, board, head, rod, center, half, depth, diameter):
    x, y, _ = center
    radius = diameter/2
    row = dict(cutter_mm=diameter, depth_mm=depth, issues=[], verified=False)
    if radius < half:
        row["issues"].append("cutter_too_narrow")
        return row
    # Enclose the expanded head projection in the slot, even at the two
    # corners nearest the closed end. A short lead-in still leaves a semicircle.
    reach = -y+q.min_gap_mm+q.allowance_mm-math.sqrt(radius**2-half**2)
    run = max(1, math.ceil(reach/q.increment_mm))*q.increment_mm
    row.update(center_end_mm=[x, -run], total_length_mm=run+radius)
    web = radius+q.min_web_mm
    stock = _box(x-web, x+web, -run-web, 0., 0., depth+q.min_floor_mm)
    # Require solid material under the entire floor and around the cut.
    # This also rejects existing holes, channels and thin local steps.
    if not math.isclose(_volume(stock), _common(board, stock), rel_tol=1e-10, abs_tol=1e-6):
        row["issues"].append("interrupted_stock_or_insufficient_wall")
        return row
    change = StepChange(basis=q.basis, original=q.board, edits=[
        dict(name="Entry", operation="remove", tool=dict(shape="box",
             lower_mm=[x-radius, -run, -1.], upper_mm=[x+radius, 1., depth])),
        dict(name="RoundEnd", operation="remove", tool=dict(shape="cylinder", axis="Z",
             center_mm=[x, -run], diameter_mm=diameter, span_mm=[-1., depth]))])
    changed, _ = _replay(board, change.edits)
    volume = depth*(diameter*run+math.pi*radius**2/2)
    if not math.isclose(_volume(board)-_volume(changed), volume, abs_tol=1e-5, rel_tol=1e-8):
        raise ValueError("unexpected slot volume")
    back, data = _roundtrip({"Board": changed})
    saved = back["Board"]
    if not _difference(changed, saved)["same_solid"]:
        raise ValueError("STEP reload changed slot geometry")
    gaps = [_gap(body, saved) for body in (head, rod)]
    row.update(head_gap_mm=gaps[0], rod_gap_mm=gaps[1], removed_mm3=volume,
               remaining_gap_mm=min(gaps)-q.allowance_mm)
    if row["remaining_gap_mm"] < q.min_gap_mm-_EPS or any(_common(body, saved) for body in (head, rod)):
        row["issues"].append("insufficient_swept_clearance")
        return row
    index = gaps.index(min(gaps))
    row.update(verified=True, change=change.model_dump(mode="json"),
               limiting_envelope=("head", "rod")[index],
               closest_points=_witnesses((head, rod)[index], saved, gaps[index]))
    if diameter == q.export_cutter_mm:
        row.update(trial=dict(sha256=hashlib.sha256(data).hexdigest(),
                              step_base64=base64.b64encode(data).decode("ascii"), production_release=False))
    return row


@screening_only
def trial_relief(q, load):
    board = _read(load(q.board))
    screw = _mounted(_read(load(q.screw.part)), q.screw.pose[:3])
    lo, hi = _bounds(board)
    if abs(lo[2]) > _EPS or abs(hi[1]) > _EPS:
        raise ValueError("expected board face at Z=0 and edge at Y=0")
    m, center, head, rod = _envelope(screw, q.float_mm)
    clearance = q.min_gap_mm+q.allowance_mm
    expanded = m["head_diameter_mm"]/2+clearance
    offset = -center[2]
    report = dict(basis=q.basis, status="hold", screw=m, shoulder_mm=center,
                  input_sha256=spec_digest(q.model_dump(mode="json")),
                  initial_overlap_mm3=_common(board, screw), required_nominal_gap_mm=clearance,
                  candidates=[], issues=[], strength_verified=False, assembly_verified=False)
    if _gap(rod, board) < clearance-_EPS or _common(rod, board):
        report["issues"].append("rod_clearance")
    if offset >= expanded or _gap(head, board) >= clearance:
        report["issues"].append("no_relief_required")
    if not report["issues"]:
        half = math.sqrt(expanded**2-offset**2)
        depth = math.ceil((expanded-offset)/q.increment_mm)*q.increment_mm
        report["minimum_width_mm"] = 2*half
        report["candidates"] = [_option(q, board, head, rod, center, half, depth, d) for d in q.cutters_mm]
    return report
