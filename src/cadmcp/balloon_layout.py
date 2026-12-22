"""Conservative trial moves for existing circular BOM balloons on one row or adjacent sides."""
from __future__ import annotations

import math
from itertools import permutations

from .detailing import _leader_enters_box, _leaders_cross, _seg_point_dist

# Registration and clearance allowances in sheet mm, not engineering tolerances.
_TIP_ERROR = .1
_MARGIN = .1


def _identity(row):
    return row["sheet"], row["view"], row["name"]


def verify_balloon_moves(before, after, edits):
    """Confirm a trial layout against the second native readback and actual print."""
    if after.get("leader_conflicts") or after.get("page") != before["page"]:
        raise ValueError("BOM balloon leaders still conflict or changed page")
    old = {_identity(row): row for row in before["balloons"]}
    new = {_identity(row): row for row in after["balloons"]}
    targets = {_identity(edit): edit["position_mm"] for edit in edits}
    if (len(old) != len(before["balloons"]) or len(new) != len(after["balloons"])
            or new.keys() != old.keys() or not targets.keys() <= old.keys()):
        raise ValueError("BOM balloon identities changed")
    for key, row in new.items():
        original = old[key]
        if (row["item"] != original["item"] or row.get("status") != "clear"
                or row.get("printed_item", {}).get("status") != "verified"
                or not row.get("position_mm") or not row.get("native_tip_mm") or not row.get("radial_stroke_mm")
                or not math.dist(row["position_mm"], targets.get(key, original["position_mm"])) <= .2
                or not math.dist(row["native_tip_mm"], original["native_tip_mm"]) <= _TIP_ERROR
                or not math.dist(row["radial_stroke_mm"][1], row["native_tip_mm"]) <= _TIP_ERROR):
            raise ValueError(f"Unverified printed BOM balloon after move: {key}")


def _clear(centers, radii, tips, moving, frame, tables):
    for i in moving:
        c, tip, r = centers[i], tips[i], radii[i]
        if math.dist(c, tip) <= r + 1:
            return False
        if any(c[k] - r < frame[k] + _MARGIN or c[k] + r > frame[k+2] - _MARGIN
               or not frame[k] < tip[k] < frame[k+2] for k in (0, 1)):
            return False
        for x, y, right, top in tables:
            if (_leader_enters_box(c, tip, (x - _MARGIN, y - _MARGIN, right + _MARGIN, top + _MARGIN))
                    or x - r <= c[0] <= right + r and y - r <= c[1] <= top + r):
                return False
        for j, other in enumerate(centers):
            if i == j:
                continue
            end = tips[j]
            if (math.dist(c, other) <= r + radii[j] + _MARGIN
                    or _seg_point_dist(c, other, end) <= r + _MARGIN
                    or _seg_point_dist(other, c, tip) <= radii[j] + _MARGIN
                    or _leaders_cross(c, tip, other, end)
                    or _seg_point_dist(tip, other, end) <= _MARGIN
                    or _seg_point_dist(end, c, tip) <= _MARGIN):
                return False
    return True


def propose_balloon_moves(page: dict, bom_checks=(), *, review_corner=False, shorten=False) -> dict | None:
    """Keep all leader tips fixed. Return review evidence only, never modify a drawing."""
    conflicts = page.get("leader_conflicts")
    if not conflicts or not (frame := page.get("frame_bounds_mm")):
        return None
    rows = page["balloons"]
    # Bound the factorial search. Use only positively identified straight leaders.
    if len(rows) > 150 or any(not row.get("native_tip_mm") or not row.get("radial_stroke_mm")
                             or row.get("status") != "clear" or not row.get("position_mm")
                             or row.get("printed_item", {}).get("status") != "verified" for row in rows):
        return None
    keys = [_identity(row) for row in rows]
    involved = {_identity(m) for issue in conflicts for m in issue["members"]}
    if (len(set(keys)) != len(keys) or not involved.issubset(keys) or not 2 <= len(involved) <= 6
            or len({k[:2] for k in involved}) != 1 or any(not all(k) for k in keys)):
        return None
    active = [i for i, key in enumerate(keys) if key in involved]
    positions = [row["position_mm"] for row in rows]
    corner = all(max(positions[i][k] for i in active) - min(positions[i][k] for i in active) > .3 for k in (0, 1))
    if corner and (not review_corner or len(active) not in (2, 3) or len(conflicts) != len(active)-1
                   or any(c.get("kind") != "crossing" or len(c["members"]) != 2 for c in conflicts)):
        return None
    native = [row["native_tip_mm"] for row in rows]
    printed = [row["radial_stroke_mm"][1] for row in rows]
    errors = [math.dist(a, b) for a, b in zip(native, printed, strict=True)]
    if any(not math.isfinite(e) or e > _TIP_ERROR for e in errors):
        return None
    tables = []
    for table in bom_checks:
        if table["page"] == page["page"]:
            if table.get("status") != "clear" or not table.get("bounds_mm"):
                return None
            tables.append(table["bounds_mm"])

    boxes = [row["circle_bounds_mm"] for row in rows]
    original = [((x + right) / 2, (y + top) / 2) for x, y, right, top in boxes]
    radii = [max(right - x, top - y) / 2 for x, y, right, top in boxes]
    if corner:
        # Two or three leaders at a corner. Require the exact same crossings
        # from both measurements and two distinct, perpendicular sides.
        pairs = {tuple(sorted(keys.index(_identity(m)) for m in c["members"])) for c in conflicts}
        for tips in (native, printed):
            actual = {(i, j) for i in active for j in active if i < j
                      and _leaders_cross(original[i], tips[i], original[j], tips[j])}
            if actual != pairs:
                return None
            sides = set()
            for i in active:
                aligned = [k for k in (0, 1) if any(j != i and abs(positions[i][k]-positions[j][k]) <= .3
                                                   for j in active)]
                if len(aligned) > 1:
                    return None
                axis = aligned[0] if aligned else int(abs(original[i][1]-tips[i][1]) >= abs(original[i][0]-tips[i][0]))
                sides.add((axis, original[i][axis] > tips[i][axis]))
            if len(sides) != 2 or len({axis for axis, _ in sides}) != 2:
                return None
    best = None
    for slots in permutations(active):
        moves = [(i, j) for i, j in zip(active, slots, strict=True) if i != j]
        if not moves:
            continue
        score = (len(moves), sum(math.dist(positions[i], positions[j]) for i, j in moves))
        if best and score >= best[0]:
            continue
        centers = original.copy()
        for i, j in moves:
            # The native annotation point is not necessarily the printed circle center.
            centers[i] = tuple(original[i][k] + positions[j][k] - positions[i][k] for k in (0, 1))
        if corner and any(sum(math.dist(centers[i], tips[i]) for i in active)
                          >= sum(math.dist(original[i], tips[i]) for i in active) for tips in (native, printed)):
            continue
        if all(_clear(centers, radii, tips, active, frame, tables) for tips in (native, printed)):
            best = score, moves
    if not best and shorten and not corner and len(active) == 2 and len(conflicts) == 2 and {
            c.get("kind") for c in conflicts} == {"crossing", "enters_circle"}:
        # Swapping two occupied positions may still leave one long leader through
        # its neighbour. Shorten that leader only, retaining the original rail.
        i, j = active
        same = [k for k in (0, 1) if abs(positions[i][k]-positions[j][k]) < .01]
        if (len(same) != 1 or any({_identity(m) for m in c["members"]} != involved for c in conflicts)
                or not all(_leaders_cross(original[i], tips[i], original[j], tips[j]) for tips in (native, printed))):
            return None
        fixed, = same
        axis = 1-fixed
        if (original[i][fixed]-native[i][fixed])*(original[j][fixed]-native[j][fixed]) <= 0:
            return None
        for moving, other in ((i, j), (j, i)):
            if not all(_seg_point_dist(original[other], original[moving], tips[moving]) <= radii[other]
                       for tips in (native, printed)):
                continue
            target = list(positions[moving])
            shift = native[moving][axis]-original[moving][axis]
            for run in range(10, 101, 5):
                if abs(shift) <= run:
                    break
                target[axis] = round(positions[moving][axis]+shift-math.copysign(run, shift), 3)
                centers = original.copy()
                centers[moving] = tuple(original[moving][k]+target[k]-positions[moving][k] for k in (0, 1))
                if not all(_clear(centers, radii, tips, active, frame, tables) for tips in (native, printed)):
                    continue
                sheet, view, name = keys[moving]
                edit = dict(op="rebuild_bom_balloon", mode="move", sheet=sheet, view=view, name=name,
                            position_mm=target)
                return dict(status="simulation_only", layout="shorten_on_rail", items=[rows[moving]["item"]],
                            movement_mm=round(math.dist(target, positions[moving]), 3),
                            max_tip_error_mm=round(max(errors), 4), proposed_edits=[edit])
    if not best:
        return None
    score, moves = best
    return {"status": "simulation_only", "max_tip_error_mm": round(max(errors), 4),
            **({"layout": "adjacent_sides"} if corner else {}),
            "movement_mm": round(score[1], 3), "items": [rows[i]["item"] for i, _ in moves],
            "proposed_edits": [{"op": "rebuild_bom_balloon", "mode": "move", "sheet": keys[i][0],
                                "view": keys[i][1], "name": keys[i][2],
                                "position_mm": [round(v, 3) for v in positions[j]]} for i, j in moves]}


def generated_balloon_moves(page, bom_checks=(), title_checks=()):
    """On a new sheet, retain the rail even when a crowded leader needs shortening."""
    bom_checks = list(bom_checks)
    for cell in title_checks:
        if cell.get("page") == page["page"]:
            if not cell.get("bounds_mm"):
                return None
            x, y, right, top = cell["bounds_mm"]
            bom_checks.append(dict(page=page["page"], status="clear",
                                   bounds_mm=[x-1, y-1, right+1, top+1]))
    trial = propose_balloon_moves(page, bom_checks, shorten=True)
    if trial:
        return trial
    if len(page.get("leader_conflicts") or ()) != 2:
        return None
    trial = propose_balloon_moves(page, bom_checks, review_corner=True)
    if not trial or trial.get("layout") != "adjacent_sides" or len(trial["proposed_edits"]) != 2:
        return None
    a, b = (edit["position_mm"] for edit in trial["proposed_edits"])
    # Cross-side moves and changes of rail remain explicit review decisions.
    if a[0] != b[0] and a[1] != b[1]:
        return None
    return trial
