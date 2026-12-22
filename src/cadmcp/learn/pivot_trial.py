"""Revolve a local pivot and assemble nominal, unthreaded seat and screw gauges."""
from itertools import combinations
import math

from ..ir.assembly_resolve import translate
from .channel_export import _solid
from .port_body import _cut, _turned
from .step_pair import _bounds, _common, _mounted, _require_solid, _volume
from .translation import _gap


def _turn(stations):
    return _solid(_turned((0., 0., 0.), (0., 0., 1.), stations))


def _check_volume(shape, area_height, name):
    if not math.isclose(_volume(shape), math.pi*area_height, rel_tol=1e-8, abs_tol=1e-6):
        raise ValueError("unexpected trial gauge volume: "+name)


def trial_pin(diameter, length, bore, counter, depth, c):
    if not (0 < bore < counter < diameter-2*c and 0 <= 2*c < length and 0 < depth < length):
        raise ValueError("invalid reference pin profile")
    r, b, cb = diameter/2, bore/2, counter/2
    stock = _turn([(0., r-c), (c, r), (length-c, r), (length, r-c)])
    pin = _cut(stock, _turn([(-1., cb), (depth, cb), (depth, b), (length+1., b)]))
    _check_volume(pin, r*r*length-2*c*c*(r-c/3)-cb*cb*depth-b*b*(length-depth), "Pivot")
    return pin


def make_trial(body, pivot_mm, top, dimensions):
    """Dimensions are in mm, with full diameters and 45° chamfers.

    The returned local pin starts at Z=0 on its counterbored end. The screw
    stops at the thread entry and the seat models only a cylindrical region
    of the mating plate. Neither gauge proves engagement or fit tolerances.
    """
    _require_solid(body)
    keys = ("diameter", "length", "bore", "counterbore", "depth", "chamfer",
            "socket_diameter", "socket_depth", "socket_chamfer", "socket_outer",
            "socket_thickness", "pilot", "head_diameter", "head_height", "shank")
    if (not isinstance(dimensions, dict) or not dimensions.keys() >= set(keys)
            or not isinstance(pivot_mm, (tuple, list)) or len(pivot_mm) != 2
            or any(type(x) not in (float, int) or not math.isfinite(x)
                   for x in (*pivot_mm, top, *(dimensions[k] for k in keys)))):
        raise ValueError("expected finite pivot location, top and mm dimensions")
    (d, length, bore, counter, depth, c, socket, recess, bevel, outer, height,
     pilot, head, head_height, shank) = (dimensions[k] for k in keys)
    if not (0 < pilot < shank <= bore < head <= counter < d-2*c and 0 <= 2*c < length
            and 0 < depth < length and head_height > 0 and d <= socket and socket+2*bevel < outer
            and 0 <= bevel < recess < min(height, length)):
        raise ValueError("inconsistent pivot, socket or screw dimensions")

    pin = trial_pin(d, length, bore, counter, depth, c)

    s, p = socket/2, pilot/2
    seat = _cut(_turn([(0., outer/2), (height, outer/2)]),
                _turn([(-1., s+bevel), (0., s+bevel), (bevel, s), (recess, s),
                       (recess, p), (height+1., p)]))
    _check_volume(seat, (outer/2)**2*height-s*s*recess-bevel**2*(s+bevel/3)-p*p*(height-recess), "Seat")

    screw = _turn([(depth-head_height, head/2), (depth, head/2), (depth, shank/2), (length, shank/2)])
    _check_volume(screw, (head/2)**2*head_height+(shank/2)**2*(length-depth), "Screw")
    bottom = top+recess-length
    pose = translate(*pivot_mm, bottom)[:3]
    parts = dict(Base=body, Pivot=_mounted(pin, pose),
                 Seat=_mounted(seat, translate(*pivot_mm, top)[:3]), Screw=_mounted(screw, pose))
    if abs(_bounds(body)[1][2]-top) > 1e-5 or _gap(body, parts["Seat"]) > 1e-5:
        raise ValueError("trial seat is not on the base top")
    for (a, left), (b_name, right) in combinations(parts.items(), 2):
        if _common(left, right) or _common(right, left):
            raise ValueError(f"trial overlap: {a}/{b_name}")
    return pin, parts
