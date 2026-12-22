"""Relocate registered counterbores and mating through pilots on new stock only."""
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _EPS, _gauge, _passage, _same
from .channel_export import _solid
from .pad_support import _boolean
from .plate_bore_map import _ends
from .port_body import _residual
from .step_change import _difference
from .step_pair import _bounds, _common, _require_solid, _volume


def _layout(sites, new_axes, pilot, web, nominal):
    _numbers([pilot, web, nominal], 3)
    if (not 0 < pilot < nominal or web <= 0 or not isinstance(sites, (list, tuple))
            or not isinstance(new_axes, (list, tuple)) or not 1 <= len(sites) == len(new_axes) <= 64):
        raise ValueError("expected matched sites, a positive web, and a pilot smaller than the nominal diameter")
    rows = []
    for site, target in zip(sites, new_axes, strict=True):
        if not isinstance(site, dict):
            raise ValueError("expected measured stack sites")
        old = tuple(_numbers(site.get("axis_mm"), 2))
        new = tuple(_numbers(target, 2))
        head, clearance, seat, recess, grip, thickness = _numbers(
            [site.get(k) for k in ("head_bore_mm", "clearance_bore_mm", "seat_z_mm",
                                   "recess_mm", "grip_mm", "tapped_thickness_mm")], 6)
        if not head > clearance > nominal or min(recess, grip, thickness) <= _EPS:
            raise ValueError("invalid measured hole dimensions")
        for row in rows:
            if math.dist(old, row["before_mm"]) <= _EPS:
                raise ValueError("duplicate source hole")
            # All recesses start at the common entry plane. This is also
            # stricter than the clearance and nominal pilot spacing limits.
            if math.dist(new, row["after_mm"])-(head+row["head_bore_mm"])/2 < web-_EPS:
                raise ValueError("insufficient inter-hole web")
        rows.append(dict(before_mm=old, after_mm=new, head_bore_mm=head, clearance_bore_mm=clearance,
                         seat_z_mm=seat, recess_mm=recess, grip_mm=grip, tapped_thickness_mm=thickness))
    return rows


def _verify(body, rows, key, pilot):
    low, high = (p[2] for p in _bounds(_require_solid(body)))
    walls, ends = _walls(body, 2), _ends(body)
    for row in rows:
        axis = row[key]
        seat = row["seat_z_mm"]
        plane = seat+row["grip_mm"]
        if pilot is None:
            bore = _passage(axis, walls, ends, 2, "clamped")
            expected = (row["head_bore_mm"], row["recess_mm"], row["clearance_bore_mm"])
            if (bore["face"] != "bottom" or bore["kind"] != "counterbore"
                    or math.dist((*bore["counterbore_mm"], bore["diameter_mm"]), expected) > 2*_EPS):
                raise ValueError(f"counterbore differs from registration at {axis}")
            levels = seat-row["recess_mm"], plane
        else:
            bore = _passage(axis, walls, ends, 1, "pilot")
            if abs(bore["diameter_mm"]-pilot) > _EPS:
                raise ValueError(f"pilot differs from registration at {axis}")
            levels = plane, plane+row["tapped_thickness_mm"]
        if max(math.dist((low, high), levels), math.dist(bore["span_mm"], levels)) > 2*_EPS:
            raise ValueError(f"layer limits differ from registration at {axis}")


def _tools(rows, key, pilot):
    for row in rows:
        axis, seat = row[key], row["seat_z_mm"]
        plane = seat+row["grip_mm"]
        if pilot is None:
            yield axis, row["head_bore_mm"], seat-row["recess_mm"], seat
            yield axis, row["clearance_bore_mm"], seat, plane
        else:
            yield axis, pilot, plane, plane+row["tapped_thickness_mm"]


def _replay(body, tools, *, restore):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse

    operation = BRepAlgoAPI_Fuse if restore else BRepAlgoAPI_Cut
    for axis, diameter, low, high in tools:
        cylinder = _gauge(axis, diameter, low, high)
        op = operation(body, cylinder)
        if not op.IsDone():
            raise ValueError(f"cannot replay opening at {axis}")
        # Merge coplanar patches left by the previous pattern before a
        # translated bore overlaps them. The inverse is checked on both solids.
        op.SimplifyResult(True, True)
        after = _solid(_boolean(op))
        delta = _volume(after)-_volume(body)
        if not _same(delta if restore else -delta, math.pi*(diameter/2)**2*(high-low)):
            raise ValueError(f"opening volume mismatch at {axis}")
        body = after
    return body


def _relocate(body, rows, web, baseline, pilot=None, nominal=None):
    old = list(_tools(rows, "before_mm", pilot))
    new = list(_tools(rows, "after_mm", pilot))
    blank = _replay(body, old, restore=True)
    # Test every new cylinder on the blank with ALL old holes removed.
    # New neighbours were checked separately to reserve one web, not two.
    for axis, diameter, low, high in new:
        required = (nominal if pilot is not None else diameter)+2*web
        envelope = _gauge(axis, required, low, high)
        expected = math.pi*(required/2)**2*(high-low)
        if _residual(envelope, blank) or not _same(_common(envelope, blank), expected):
            raise ValueError(f"insufficient full-depth radial web at {axis}, Z={low:g}..{high:g}")
    revised = _replay(blank, new, restore=False)
    _verify(revised, rows, "after_mm", pilot)
    change = _difference(body, revised)
    if not _same(change["added"]["volume_mm3"], change["removed"]["volume_mm3"]):
        raise ValueError("material balance failed for pattern move")
    if baseline:
        # The first restoration and recut already form the inverse. Preserve
        # the original object and its face identities for the unchanged case.
        inverse, revised = change, body
    else:
        restored = _replay(revised, new, restore=True)
        if not _difference(blank, restored)["same_solid"]:
            raise ValueError("unexplained geometry outside the registered holes")
        inverse = _difference(body, _replay(restored, old, restore=False))
    if not inverse["same_solid"]:
        raise ValueError("inverse pattern replay did not recover the source solid")
    return revised, dict(added_mm3=change["added"]["volume_mm3"], removed_mm3=change["removed"]["volume_mm3"],
                         volume_delta_mm3=change["volume_delta_mm3"], inverse_same_solid=True,
                         residual_added_mm3=inverse["added"]["volume_mm3"],
                         residual_removed_mm3=inverse["removed"]["volume_mm3"])


def relocate_pattern(clamped, tapped, sites, pilot_mm, new_axes_mm, web_min_mm, nominal_mm):
    """Return two new nominal solids and their replay evidence. No repair of existing parts."""
    rows = _layout(sites, new_axes_mm, pilot_mm, web_min_mm, nominal_mm)
    _verify(clamped, rows, "before_mm", None)
    _verify(tapped, rows, "before_mm", pilot_mm)
    baseline = all(row["before_mm"] == row["after_mm"] for row in rows)
    upper, first = _relocate(clamped, rows, web_min_mm, baseline)
    lower, second = _relocate(tapped, rows, web_min_mm, baseline, pilot_mm, nominal_mm)
    if not baseline and not first["added_mm3"] and not second["added_mm3"]:
        raise ValueError("no geometric change in the registered pattern")
    return upper, lower, dict(passed=True, baseline=baseline, sites=rows, clamped=first, tapped=second,
                              verified_web_min_mm=web_min_mm, pilot_mm=pilot_mm, nominal_mm=nominal_mm,
                              new_manufacture_only=True, thread_verified=False, production_release=False)
