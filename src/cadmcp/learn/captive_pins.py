"""Rear-loaded flanged pins on a newly made plate. Nominal geometry only."""
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _contact, _EPS, _gauge, _passage, _planes, _same
from .backed_pattern import _replay
from .backed_pins import _stock, _straight_runs
from .backed_support import _support_area
from .plate_bore_map import _ends
from .step_change import _difference
from .step_pair import _bounds, _common, _mounted, _require_solid
from .translation import _gap


def _registered(clamped, tapped, proof, diameter, bore, web, margin, tip, start, rear):
    """Remeasure the actual shaft mouths and the entire longest contact generator."""
    sites = proof.get("sites") if isinstance(proof, dict) else None
    if (not isinstance(sites, (list, tuple)) or not 1 <= len(sites) <= 64
            or proof.get("passed") is not True or proof.get("inverse_same_solid") is not True):
        raise ValueError("expected verified straight pin layout")
    actual = _numbers([proof.get(key) for key in ("mating_z_mm", "tapped_thickness_mm", "removed_mm3")], 3)
    if (math.dist(actual[:2], (start, rear-start)) > 2*_EPS
            or not _same(actual[2], math.pi*diameter**2/4*(rear-start)*len(sites))):
        raise ValueError("stale straight pin layout")
    bounds = _bounds(_require_solid(clamped))
    if abs(start-bounds[1][2]) > _EPS or tip < bounds[0][2]-_EPS:
        raise ValueError("invalid mating plane or maximum pin projection")
    walls, ends = _walls(tapped, 2), _ends(tapped)
    sides, rows = {}, []
    for site in sites:
        if not isinstance(site, dict) or site.get("side") not in ("+X", "-X", "+Y", "-Y"):
            raise ValueError("invalid pin side")
        side = site["side"]
        axis = tuple(_numbers(site.get("axis_mm"), 2))
        offset, gap = _numbers([site.get("offset_mm"), site.get("gap_mm")], 2)
        if side not in sides:
            sides[side] = _straight_runs(clamped, bounds, side, tip, start)
        i, sign, location, runs = sides[side]
        if gap < 0 or abs(axis[i]-location-sign*(diameter/2+gap)) > _EPS or abs(axis[1-i]-offset) > _EPS:
            raise ValueError(f"pin axis differs from registered side at {axis}")
        margins = [min(offset-a, b-offset)-diameter/2 for a, b in runs if a <= offset <= b]
        if len(margins) != 1 or margins[0] < margin-_EPS:
            raise ValueError(f"interrupted side or insufficient margin at maximum pin projection {axis}")
        if any(math.dist(axis, r["axis_mm"])-bore < web-_EPS for r in rows):
            raise ValueError("insufficient inter-counterbore web")
        hole = _passage(axis, walls, ends, 1, "pin")
        if math.dist((hole["diameter_mm"], *hole["span_mm"]), (diameter, start, rear)) > 2*_EPS:
            raise ValueError(f"changed straight pin opening at {axis}")
        rows.append(dict(side=side, axis_mm=axis, offset_mm=offset, gap_mm=gap, side_margin_mm=margins[0]))
    return rows


def _machine(tapped, rows, diameter, bore, start, seat, rear, web):
    # Restore all pilot holes before probing material. Pair spacing shares one web.
    pilots = [(row["axis_mm"], diameter, start, rear) for row in rows]
    blank = _replay(tapped, pilots, restore=True)
    cuts = []
    for axis, *_ in pilots:
        for size, low, high in ((diameter, start, seat), (bore, seat, rear)):
            _stock(blank, axis, size+2*web, low, high, "shaft web" if low == start else "counterbore web")
            cuts.append((axis, size, low, high))
    revised = _replay(blank, cuts, restore=False)
    walls, ends = _walls(revised, 2), _ends(revised)
    for axis, *_ in pilots:
        opening = _passage(axis, walls, ends, 2, "rear pin")
        if (opening["face"] != "top" or opening["kind"] != "counterbore"
                or math.dist((*opening["counterbore_mm"], opening["diameter_mm"], *opening["span_mm"]),
                             (bore, rear-seat, diameter, start, rear)) > 3*_EPS):
            raise ValueError(f"changed rear opening at {axis}")
    delta = _difference(tapped, revised)
    removed = math.pi*(bore**2-diameter**2)/4*(rear-seat)*len(rows)
    if delta["added"]["count"] or not _same(delta["removed"]["volume_mm3"], removed):
        raise ValueError("unexpected material change during rear counterboring")
    # Fill only the rear layer, then reopen the original cylindrical bore there.
    filled = _replay(revised, cuts[1::2], restore=True)
    restored = _replay(filled, [(a, diameter, seat, rear) for a, *_ in pilots], restore=False)
    if not _difference(tapped, restored)["same_solid"]:
        raise ValueError("inverse counterbore replay did not recover the through-drilled plate")
    return revised, delta["removed"]["volume_mm3"]


def captive_layout(clamped, tapped, backing, proof, diameter_mm, head_diameter_mm, head_thickness_mm,
                   recess_depth_mm, total_length_mm, web_min_mm, *, head_bore_mm=None, side_margin_mm=0.):
    """Return new plate, pins against the backing, and evidence for both axial limits.

    The input tapped plate already has the through bores from pin_layout. Rear access
    is along -Z with backing removed. In service +Z motion is stopped by the backing.
    """
    shaft, head = diameter_mm, head_diameter_mm
    bore = head if head_bore_mm is None else head_bore_mm
    _numbers([shaft, head, bore, head_thickness_mm, recess_depth_mm, total_length_mm,
              web_min_mm, side_margin_mm], 8)
    start, rear = (p[2] for p in _bounds(_require_solid(tapped)))
    stop, back = (p[2] for p in _bounds(_require_solid(backing)))
    if (not 0 < shaft < head <= bore or web_min_mm <= 0 or side_margin_mm < 0
            or not 0 < head_thickness_mm <= recess_depth_mm < rear-start < total_length_mm):
        raise ValueError("invalid flanged pin dimensions, projection or web")
    if abs(stop-rear) > _EPS:
        raise ValueError("backing does not meet the tapped plate")
    seat = rear-recess_depth_mm
    travel = recess_depth_mm-head_thickness_mm
    tip = rear-total_length_mm
    forward = tip-travel
    rows = _registered(clamped, tapped, proof, shaft, bore, web_min_mm, side_margin_mm, forward, start, rear)
    for row in rows:
        _stock(backing, row["axis_mm"], head, stop, back, "solid flange backing")
    revised, removed = _machine(tapped, rows, shaft, bore, start, seat, rear, web_min_mm)
    _contact(clamped, revised, start)
    _contact(revised, backing, rear)
    pins = []
    # The two axial sweeps are exact unions. At the clear end the tip just meets
    # the rear entry plane. At full insertion the flange bears on the shoulder.
    shaft_range = (forward, rear+total_length_mm-head_thickness_mm)
    head_range = (seat, rear+total_length_mm)
    for row in rows:
        axis = row["axis_mm"]
        pin = _replay(_gauge(axis, shaft, tip, rear-head_thickness_mm),
                      [(axis, head, rear-head_thickness_mm, rear)], restore=True)
        seated = _mounted(pin, ((1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, -travel)))
        shoulder, = _planes(seated, seat, -1)
        tail, = _planes(pin, rear, 1)
        seat_area = _support_area(shoulder, _planes(revised, seat, 1),
                                  math.pi*(head**2-shaft**2)/4, "shoulder", axis)
        back_area = _support_area(tail, _planes(backing, rear, -1), math.pi*head**2/4, "backing", axis)
        rod = _gauge(axis, shaft, *shaft_range)
        flange = _gauge(axis, head, *head_range)
        if (any(_common(sweep, body) for sweep in (rod, flange) for body in (clamped, revised))
                or abs(_gap(rod, clamped)-row["gap_mm"]) > _EPS):
            raise ValueError(f"blocked rear pin path at {axis}")
        if _common(pin, backing) or abs(_gap(seated, backing)-travel) > _EPS:
            raise ValueError(f"invalid axial pin limits at {axis}")
        pins.append(pin)
        row.update(pin_z_mm=(tip, rear), forward_pin_z_mm=(forward, rear-travel),
                   shoulder_area_mm2=seat_area, backing_area_mm2=back_area,
                   shaft_sweep_z_mm=shaft_range, head_sweep_z_mm=head_range)
    return revised, pins, dict(
        passed=True, sites=rows, mating_z_mm=start, tapped_thickness_mm=rear-start, seat_z_mm=seat,
        axial_float_mm=travel, projection_range_mm=[start-tip, start-forward], guide_length_mm=seat-start,
        insertion_travel_mm=rear-forward, removed_mm3=removed, verified_web_min_mm=web_min_mm,
        inverse_same_solid=True, backing_verified=True, backing_removal_required=True,
        insertion_path_checked=True, extraction_path_checked=True, fit_verified=False,
        new_manufacture_only=True, production_release=False)
