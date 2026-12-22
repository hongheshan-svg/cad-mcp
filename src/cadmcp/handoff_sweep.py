"""Bound the closest approach on one occupied, fixed-orientation index leg."""
from copy import deepcopy
from heapq import heappop, heappush
import math

from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import matmul, rotate_xyz, translate
from .learn.shim_entry import _distance
from .learn.step_pair import _bounds, _mounted
from .learn.step_scene import EPS

HEAD = ("Adapter", "Tool", "Carriage", "Finger1", "Finger2")
BAND_MM = .05


def _separation(body, fixed, delta):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    moved = _mounted(body, translate(delta, 0, 0)[:3], copy=False)
    q = BRepExtrema_DistShapeShape(moved, fixed)
    if not q.IsDone() or not q.NbSolution() or not math.isfinite(q.Value()) or q.Value() < 0:
        raise ValueError("no reliable STEP separation for index sweep")
    return 0. if q.InnerSolution() else q.Value()


def closest_index(moving, fixed, interval, gap, *, budget=2048, clearance_only=False):
    """The heap partitions the whole path for every moving/fixed pair.

    Each midpoint distance minus the half interval is a lower bound on that
    interval by the triangle inequality. Swept boxes provide a second bound.
    Never discard an unresolved interval on reaching the query budget.
    """
    from OCP.StdFail import StdFail_NotDone

    start, end = interval
    if not moving or not fixed or gap < 0 or not all(map(math.isfinite, (start, end, gap))) or start == end:
        raise ValueError("require moving and fixed bodies and a nonempty index leg")
    boxes = {k: tuple(zip(*_bounds(v))) for k, v in moving.items()}
    obstacles = {k: tuple(zip(*_bounds(v))) for k, v in fixed.items()}
    queue = []

    def add(i, j, a, b, bound):
        (low, high), y, z = boxes[i]
        swept = ((low+a, high+b), y, z)
        box_gap = _distance(swept, obstacles[j])
        heappush(queue, (max(0., bound, box_gap-EPS), i, j, a, b))

    for i in moving:
        for j in fixed:
            add(i, j, min(interval), max(interval), 0.)
    result = dict(status="unresolved", required_gap_mm=gap, pair_count=len(queue),
                  interval_mm=[start, end], band_mm=BAND_MM, checks=0)
    best = math.inf
    while True:
        lower, i, j, a, b = queue[0]
        result["lower_bound_mm"] = lower
        if best <= gap+EPS:
            return dict(result, status="gap_review")
        if clearance_only and lower > gap+EPS:
            # Every pair over every remaining interval has a certified bound.
            # No need to locate a nearest witness just to rule out interference.
            return dict(result, status="separated", minimum_located=False)
        if best-lower <= BAND_MM and lower > gap+EPS:
            return dict(result, status="separated")
        if result["checks"] >= budget or b-a <= EPS:
            return result
        mid = (a+b)/2
        try:
            value = _separation(moving[i], fixed[j], mid)
        except (StdFail_NotDone, RuntimeError, ValueError):
            return dict(result, reason="distance_unavailable")
        result["checks"] += 1
        if value < best:
            best = value
            result.update(moving=i, against=j, offset_mm=mid, distance_mm=value,
                          fraction=(mid-start)/(end-start))
        heappop(queue)
        bound = max(lower, value-(b-a)/2-EPS)
        add(i, j, a, mid, bound)
        add(i, j, mid, b, bound)


def _placed(trial, phase, load, measured=None):
    refs = {v["file"]: v for v in trial["sources"].values()}
    bodies, placed = {}, {}
    for item in trial["poses"][phase]["components"]:
        key, file = item["id"], item["source"].removeprefix("file:")
        if file not in bodies:
            bodies[file] = load(refs[file])
        pose = item["place"]
        matrix = (measured[key] if measured is not None else
                  matmul(translate(*pose["offset"]), rotate_xyz(*pose["rotate"])))
        placed[key] = _mounted(bodies[file], matrix[:3])
    return {k: placed[k] for k in HEAD}, {k: v for k, v in placed.items() if k not in HEAD}


def index_witness(trial, load):
    path = trial["index_path"]
    mid = trial["crossing_x_mm"]
    interval = [x-mid for x in path["station_x_mm"]]
    result = closest_index(*_placed(trial, "crossing", load), interval, path["gap_mm"])
    trial["index_sweep"] = result
    if result["status"] != "separated":
        return
    offset = result["offset_mm"]
    result["head_datum_x_mm"] = mid+offset
    pose = deepcopy(trial["poses"]["crossing"])
    pose.update(name="IndexNear", title="空爪越站最小间隙复核")
    pose["part_no"] = trial["poses"]["landing"]["part_no"]+"-N"
    for item in pose["components"]:
        if item["id"] in HEAD:
            item["place"]["offset"][0] += offset
    trial["poses"]["nearest"] = AssemblySpec(**pose).model_dump(mode="json")
    sheet = deepcopy(trial["assembly_drawing"])
    sheet["model"] = pose["name"]
    sheet["notes"][0] = "空爪横移单一姿态，禁止投产。"
    travel = offset-interval[0]
    sheet["notes"].append(f"第{trial['active']}站至第{trial['next_station']}站，图示横移{travel:.3f} mm。")
    sheet["notes"].append(f"图示姿态名义间隙约{result['distance_mm']:.3f} mm。")
    trial["index_drawing"] = DrawingSpec(**sheet).for_ai().planning_payload()


def check_index_witness(trial, snapshot, occurrences, load):
    """Recompute the whole leg from the saved occurrence frames, not a fitted pose."""
    locations = {v["path"][0]: v["matrix_mm"] for v in snapshot["locations"]}
    frames = {k: locations[v] for k, v in occurrences.items()}
    moving, fixed = _placed(trial, "nearest", load, frames)
    plan = trial["index_sweep"]
    interval = [x-plan["offset_mm"] for x in plan["interval_mm"]]
    result = closest_index(moving, fixed, interval, plan["required_gap_mm"])
    measured = _separation(moving[plan["moving"]], fixed[plan["against"]], 0.)
    result.update(witness_distance_mm=measured, witness_moving=plan["moving"], witness_against=plan["against"],
                  matched=(result["status"] == "separated" and abs(measured-plan["distance_mm"]) <= 5*EPS
                           and measured-result["lower_bound_mm"] <= BAND_MM+5*EPS))
    return result
