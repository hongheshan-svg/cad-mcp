"""Check declared X translations of horizontal through slots in the same STEP frame."""
import hashlib
import math

from ..stepped_joint import _numbers
from .channel_export import _solid
from .pad_support import _boolean
from .plate_bore_map import _ends as _bore_ends
from .slot_revision import _slots
from .step_change import _difference
from .step_pair import _common, _read, _volume

_EPS = 1e-7


def _change_area(distance, width, pitch):
    """One side of the symmetric difference of two horizontal capsules."""
    if distance <= pitch:
        return distance*width
    gap, r = distance-pitch, width/2
    area = width*pitch+math.pi*r*r
    if gap >= width:
        return area
    # The facing semicircles still share a lens.
    return area-2*r*r*math.acos(gap/width)+gap*math.sqrt(r*r-(gap/2)**2)


def _plan(moves):
    if not isinstance(moves, list) or not 1 <= len(moves) <= 64:
        raise ValueError("expected 1 to 64 independent slot moves")
    rows, masks = [], []
    for move in moves:
        if not isinstance(move, dict):
            raise ValueError("expected an explicit slot move")
        before, after, span = (tuple(_numbers(move.get(key), 2))
                               for key in ("before_mm", "after_mm", "span_mm"))
        width, pitch = _numbers([move.get("width_mm"), move.get("center_distance_mm")], 2)
        distance = abs(before[0]-after[0])
        if min(width, pitch, span[1]-span[0], distance) <= _EPS or before[1] != after[1]:
            raise ValueError("expected a nonzero X translation of a horizontal through slot")
        for x, y in (before, after):
            for u, v, radius, half, levels in masks:
                if min(span[1], levels[1]) <= max(span[0], levels[0]):
                    continue
                dx = max(0., abs(x-u)-pitch/2-half)
                if math.hypot(dx, y-v) <= width/2+radius+_EPS:
                    raise ValueError("duplicate or overlapping masks between different slot moves")
        masks.extend((x, y, width/2, pitch/2, span) for x, y in (before, after))
        expected = _change_area(distance, width, pitch)*(span[1]-span[0])
        rows.append(dict(before_mm=before, after_mm=after, width_mm=width, center_distance_mm=pitch,
                         span_mm=span, expected_each_mm3=expected, added_mm3=None, removed_mm3=None,
                         issues=[], passed=False))
    return rows


def _matches(actual, row, side):
    x, y = row[side + "_mm"]
    half = row["center_distance_mm"]/2
    if abs(actual["width_mm"]-row["width_mm"]) > _EPS:
        return False
    openings = sorted(actual["openings"], key=lambda o: o["center_mm"][2])
    for mouth, z in zip(openings, row["span_mm"], strict=True):
        left, right = sorted(mouth["end_centers_mm"])
        if math.dist(left, (x-half, y, z)) > _EPS or math.dist(right, (x+half, y, z)) > _EPS:
            return False
    return True


def _same(a, b):
    return math.isclose(a, b, rel_tol=1e-8, abs_tol=1e-5)


def _fill(solid, tool):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    filled = _solid(_boolean(BRepAlgoAPI_Fuse(solid, tool)))
    if not _same(_volume(filled)-_volume(solid), _volume(tool)):
        raise ValueError("filled volume disagrees with the measured slot")
    return filled


def _round_openings(first, second):
    # A Boolean may merge nearly coincident rims even though the two STEP
    # circle axes differ. Check every Z-normal circular mouth independently.
    old, new = (_bore_ends(body)[0] for body in (first, second))
    if max(len(old), len(new)) > 512:
        raise ValueError("too many circular plate openings")
    unmatched = list(new)
    missing = []
    for rim in old:
        candidates = [r for r in unmatched if math.dist(rim, r) <= _EPS]
        if len(candidates) == 1:
            unmatched.remove(candidates[0])
        else:
            missing.append(rim)

    def label(r):
        x, y, z, d, sign = r
        return dict(center_mm=(x, y, z), diameter_mm=d, normal_z=sign)

    return dict(passed=not missing and not unmatched, tolerance_mm=_EPS, before_count=len(old), after_count=len(new),
                missing=[label(r) for r in missing[:16]], unexpected=[label(r) for r in unmatched[:16]],
                truncated=max(len(missing), len(unmatched)) > 16)


def verify_slot_shift(original: bytes, revised: bytes, moves: list[dict]) -> dict:
    """Read both files independently and fill only each side's own verified openings."""
    rows = _plan(moves)
    first, second = _read(original), _read(revised)
    expected = math.fsum(row["expected_each_mm3"] for row in rows)
    change = _difference(first, second)
    issues = []
    result = dict(passed=False, issues=issues, moves=rows, expected_each_mm3=expected, residual=None,
                  original_sha256=hashlib.sha256(original).hexdigest(),
                  revised_sha256=hashlib.sha256(revised).hexdigest(),
                  added_mm3=change["added"]["volume_mm3"], removed_mm3=change["removed"]["volume_mm3"],
                  native_verified=False, production_release=False)
    if any(not _same(result[key], expected) for key in ("added_mm3", "removed_mm3")):
        issues.append("unexpected_change_volume")
    result["round_openings"] = _round_openings(first, second)
    if not result["round_openings"]["passed"]:
        issues.append("round_openings_changed")
    tables = {}
    for side, solid in (("before", first), ("after", second)):
        try:
            tables[side] = _slots(solid)
        except ValueError:
            issues.append(f"unverified_{side}_openings")
            tables[side] = []
    left, right = first, second
    for row in rows:
        tools = {}
        for side, table in tables.items():
            found = [tool for actual, tool in table if _matches(actual, row, side)]
            if len(found) != 1:
                row["issues"].append(f"{side}_slot_missing_or_ambiguous")
            else:
                tools[side] = found[0]
        if len(tools) == 2:
            # Each tool is a complete extrusion verified against both measured
            # rims and the intervening STEP walls, not a box around the change.
            row["added_mm3"] = _common(second, tools["before"])
            row["removed_mm3"] = _common(first, tools["after"])
            if any(not _same(row[key], row["expected_each_mm3"]) for key in ("added_mm3", "removed_mm3")):
                row["issues"].append("slot_change_volume")
            left = _fill(left, tools["before"])
            right = _fill(right, tools["after"])
        row["passed"] = not row["issues"]
    if not all(row["passed"] for row in rows):
        issues.append("slot_move_mismatch")
    if all(row["added_mm3"] is not None for row in rows):
        # Filling both footprints on both sides could erase an undeclared cut.
        result["residual"] = _difference(left, right)
        if not result["residual"]["same_solid"]:
            issues.append("unexplained_geometry")
    result["passed"] = not issues
    return result
