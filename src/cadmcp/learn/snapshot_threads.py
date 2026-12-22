"""Reconcile all nominal STEP overlaps with declared socket screw and pilot pairs."""
from collections import Counter
from itertools import combinations
import math

from ..errors import CadError
from ..ir.assembly_resolve import invert_rigid
from ..standards import tap_drill
from ..traverse_trial import _walls
from .backed_joint import _EPS, _gauge, _passage, _same
from .plate_bore_map import _ends
from .port_body import _cut, _turned
from .socket_cap import measure_socket_cap
from .step_change import _difference
from .step_pair import _bounds, _overlap, _require_solid


def _declarations(placed, pairs):
    if not isinstance(pairs, (list, tuple)):
        raise ValueError("expected an explicit screw receiver pair list")
    declared, screws, receivers = {}, set(), set()
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("invalid screw receiver pair")
        screw, receiver = pair
        if (screw not in placed or receiver not in placed or screw == receiver
                or screw in screws or screw in receivers or receiver in screws):
            raise ValueError(f"missing or ambiguous screw receiver pair: {screw}, {receiver}")
        screws.add(screw)
        receivers.add(receiver)
        declared[frozenset(pair)] = (screw, receiver)
    return declared


def _contacts(placed, contacts):
    total = math.comb(len(placed), 2)
    if (contacts.get("basis") != "planned_step" or contacts.get("complete") is not True
            or contacts.get("outside_scope") != 0 or contacts.get("total_pairs") != total
            or not isinstance(contacts.get("pairs"), list)):
        raise ValueError("incomplete contact evidence")
    rows, counts = {}, Counter()
    for row in contacts["pairs"]:
        a, b, status = row["a"], row["b"], row["status"]
        key = frozenset((a, b))
        if (a not in placed or b not in placed or a == b or key in rows
                or status not in ("overlap", "contact_review", "separated")):
            raise ValueError(f"unknown, duplicate or unresolved contact: {a}, {b}")
        volume = row["overlap_mm3"]
        if (not math.isfinite(volume) or volume < 0 or (volume > 0) != (status == "overlap")
                or not math.isfinite(row["gap_mm"]) or row["gap_mm"] < 0):
            raise ValueError(f"inconsistent contact measurements: {a}, {b}")
        rows[key] = row
        counts[status] += 1
    counts["box_separated"] = total-len(rows)
    if (Counter(contacts["counts"]) != counts
            or contacts.get("no_overlap_detected") is not (counts["overlap"] == 0)):
        raise ValueError("contact summary differs from pair evidence")
    return rows


def _nominal(screw, receiver, body, pilot, volume, intersection):
    dimensions = measure_socket_cap(body)
    frame = dimensions["frame"]
    direction = 1 if frame[2][2] > 0 else -1
    if math.dist(frame[2][:3], (0., 0., direction)) > 1e-9:
        raise ValueError("only Z-axis socket screws are supported")
    x, y, shoulder = (r[3] for r in invert_rigid(frame)[:3])
    hole = _passage((x, y), *pilot, 1, "pilot")
    shank, diameter = dimensions["shank_mm"], hole["diameter_mm"]
    # No pitch is registered here. Restrict this nominal review to the
    # existing coarse metric pilot table, without inferring an actual thread.
    if (abs(shank-round(shank)) > _EPS or abs(tap_drill(f"M{round(shank)}")-diameter) > _EPS
            or not 0 < diameter < shank):
        raise ValueError("pilot differs from supported nominal tap drill")
    low, high = hole["span_mm"]
    entry = low if direction == 1 else high
    start = direction*(entry-shoulder)
    length = dimensions["length_mm"]
    chamfer = dimensions["tip_chamfer_mm"]
    radius = shank/2
    if not (start >= -_EPS and start+_EPS < length-chamfer and 0 < chamfer < radius
            and length-start < high-low-_EPS):
        raise ValueError("unsupported head, shank or tip position in through pilot")

    # Build the allowed annulus independently. Trimming a straight cylinder
    # alone would falsely credit the missing cone at the screw's 45-degree tip.
    rod = _turned((x, y, shoulder), (0, 0, direction),
                  [(start, radius), (length-chamfer, radius), (length, radius-chamfer)])
    expected = _cut(rod, _gauge((x, y), diameter, low-1., high+1.))
    delta = _difference(expected, intersection)
    if not delta["same_solid"]:
        raise ValueError("extra penetration or missing material in nominal thread annulus")
    return dict(screw=screw, receiver=receiver, axis_mm=(x, y), direction_z=direction,
                shank_mm=shank, pilot_mm=diameter, pilot_span_mm=(low, high),
                insertion_mm=length-start, tip_chamfer_mm=chamfer, overlap_mm3=volume,
                same_solid=True, thread_verified=False)


def check_threads(placed: dict, contacts: dict, pairs: list[tuple[str, str]]) -> dict:
    """A clean result only identifies shapes eligible for review. No collision waiver."""
    verified, issues = [], []
    report = dict(status="blocked", verified_pairs=verified, issues=issues, thread_verified=False,
                  clearance_verified=False, production_release=False, assembly_authorized=False)
    try:
        if not isinstance(placed, dict) or not 1 <= len(placed) <= 64 or not isinstance(contacts, dict):
            raise ValueError("expected a contact report and 1 to 64 installed solids")
        declared = _declarations(placed, pairs)
        rows = _contacts(placed, contacts)
        boxes = {k: _bounds(_require_solid(v)) for k, v in placed.items()}
        pilots = {}
        for a, b in combinations(placed, 2):
            key = frozenset((a, b))
            row = rows.get(key)
            # Rebuild the broad phase from the supplied solids. A stale report
            # cannot hide an unreported intersection behind a box-only count.
            disjoint = any(max(x, u) > min(y, v)+_EPS for x, y, u, v in
                           zip(*boxes[a], *boxes[b], strict=True))
            if not disjoint and row is None:
                issues.append(f"missing contact evidence: {a}, {b}")
                continue
            volume, region = (0., None) if disjoint else _overlap(placed[a], placed[b])
            if row is not None and (bool(volume) != (row["status"] == "overlap")
                                    or not _same(volume, row["overlap_mm3"])):
                issues.append(f"changed contact evidence: {a}, {b}")
                continue
            if not volume:
                if key in declared:
                    issues.append(f"declared overlap absent: {a}, {b}")
                continue
            if key not in declared:
                issues.append(f"undeclared overlap: {a}, {b}")
                continue
            location = tuple(n for pt in row["overlap_bounds_mm"] for n in pt)
            if not math.dist(sum(_bounds(region), ()), location) <= 2*_EPS:
                issues.append(f"changed overlap location: {a}, {b}")
                continue
            screw, receiver = declared[key]
            try:
                if receiver not in pilots:
                    pilots[receiver] = _walls(placed[receiver], 2), _ends(placed[receiver])
                item = _nominal(screw, receiver, placed[screw], pilots[receiver], volume, region)
                if any(r["receiver"] == receiver and math.dist(item["axis_mm"], r["axis_mm"]) <= _EPS
                       for r in verified):
                    raise ValueError("more than one screw claims the same pilot")
                verified.append(item)
            except (CadError, ValueError, RuntimeError, ArithmeticError) as exc:
                issues.append(f"{screw}, {receiver}: {exc}")
        if not issues and len(verified) == len(declared):
            report["status"] = "review_only"
    except (CadError, KeyError, TypeError, AttributeError, ValueError, RuntimeError, ArithmeticError) as exc:
        issues.append(f"incomplete nominal thread evidence: {exc}")
    return report
