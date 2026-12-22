"""Reuse a pair of space gauges only across equivalent retracted cylinder ends."""
import math

from pydantic import Field, model_validator

from .counterhold import screen_pair
from .cylinder_trial import recognize
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.assembly_resolve import matmul, rotate_xyz, translate
from .ir.common import Strict
from .jaw_contact import _difference
from .learn.step_pair import _bounds, _mounted, _overlap
from .locknut_access import EPS, LocknutAccess, Size, _flats, screen_access
from .traverse_trial import _walls


class RetractedCylinder(Strict):
    source: RouteExport
    body_count: int = Field(ge=3, le=32)
    stroke_mm: Size
    projection_mm: Size


class CylinderToolFamily(Strict):
    basis: Label
    reference: RetractedCylinder
    variants: dict[Label, RetractedCylinder] = Field(min_length=1, max_length=16)
    tip_length_mm: Size
    access: LocknutAccess

    @model_validator(mode="after")
    def retracted_only(self):
        a = self.access
        h = a.counterhold
        if not h or a.low or a.high or h.low or h.high or h.turn:
            raise ValueError("require paired gauges without mounted assembly trials or turns")
        if bool(a.saved) != bool(h.saved):
            raise ValueError("verify both gauges together")
        if a.saved and a.saved.native_sha256 == h.saved.native_sha256:
            raise ValueError("require distinct saved gauges")
        return self


def _frame(group):
    # Cyclic permutation with two sign flips preserves handedness.
    i, sign = group["axis"], group["sign"]
    frame = [[0.]*4 for _ in range(4)]
    frame[0][i] = frame[1][(i+1) % 3] = sign
    frame[2][(i+2) % 3] = frame[3][3] = 1.
    return matmul(translate(-sign*group["tip_mm"], 0., 0.), frame)


def _end(member, solids, length):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    g = recognize(member, solids)
    frame = _frame(g)
    rod = _mounted(solids[g["rod"]], frame[:3])
    _, flats = _flats(rod, (0., 0.), rod=True)
    frame = matmul(rotate_xyz(90-flats[0][0], 0., 0.), frame)
    bodies = [_mounted(obj, frame[:3]) for obj in solids]
    rod, nut = bodies[g["rod"]], bodies[g["nut"]]
    scene = {f"Body{i}": s for i, s in enumerate(bodies) if i not in (g["rod"], g["nut"])}
    scene["Rod"] = rod
    across, flats = _flats(rod, (0., 0.), rod=True)
    hexagon, _ = _flats(nut, (0., 0.))
    low, high = _bounds(rod)
    back = min(_bounds(f)[0][0] for _, _, f in flats)
    if -length >= min(back, _bounds(nut)[0][0])-EPS or low[0] >= -length:
        raise ValueError("tip sample must include the whole nut and both flats, with stock behind them")

    def cut(start):
        box = BRepPrimAPI_MakeBox(gp_Pnt(start, low[1]-1, low[2]-1), gp_Pnt(1., high[1]+1, high[2]+1))
        return _overlap(rod, box.Shape())[1]

    # Extract the full circular section in front of the nut, clear of the flats.
    x = -member.projection_mm
    walls = [d for y, z, d, a, b in _walls(cut(x), 0, inner=False)
             if math.hypot(y, z) < EPS and a <= x+EPS < b]
    if len(walls) != 1 or walls[0] <= across+EPS:
        raise ValueError("require a full round rod section at the nut face")
    info = dict(cylinder=g, frame_mm=frame, rod_across_mm=across, nut_across_mm=hexagon,
                diameter_mm=walls[0], native_sha256=member.source.native_sha256,
                sha256=member.source.sha256, configuration=member.source.configuration)
    return info, cut(-length), nut, scene


def _screen(access, info, nut, scene, gauge, counter):
    a = screen_access(access, nut, (0., 0.), scene, gauge)
    b = screen_pair(access, a, nut, scene, info["diameter_mm"], counter)
    pairs = {(r["rod_deg"], r["nut_deg"]) for r in b["pairs"] if r["clearance_proven"]}
    specs = {k: row.pop("specs") for k, row in (("nut", a), ("rod", b)) if "specs" in row}
    info.update(access=a, counterhold=b)
    return specs, pairs


def _identity(member):
    source = member.source
    return (source.native_sha256, source.configuration, source.sha256, member.body_count,
            member.stroke_mm, member.projection_mm)


def plan_family(q, load, gauge=None, counter=None, *, verify_alias=None):
    """Keep at most the reference contact solids and one other cylinder in memory."""
    if (bool(q.access.saved) != (gauge is not None) or (counter is None) != (gauge is None)):
        raise ValueError("missing gauge evidence")
    ref, tip, nut, scene = _end(q.reference, load(q.reference), q.tip_length_mm)
    recipes, common = _screen(q.access, ref, nut, scene, gauge, counter)
    del scene
    issues = [] if common else ["reference_has_no_clear_pair"]
    variants = {}
    owners = {_identity(q.reference): dict(role="reference")}
    aliases = {}
    for key, member in q.variants.items():
        identity = _identity(member)
        if verify_alias is not None and identity in owners:
            # Authorize both original paths and check both hashes even on a cache hit.
            verify_alias(member.source)
            aliases[key] = owners[identity]
            continue
        owners[identity] = dict(role="variant", key=key)
        info, sample, other, surroundings = _end(member, load(member), q.tip_length_mm)
        differences = dict(rod=_difference(tip, sample), nut=_difference(nut, other))
        same = max(differences.values()) <= EPS and all(
            abs(info[k]-ref[k]) <= EPS for k in ("diameter_mm", "rod_across_mm", "nut_across_mm"))
        variants[key] = dict(info, differences_mm3=differences, equivalent_contact_geometry=same)
        row = variants[key]
        if not same:
            row["issues"] = ["different_contact_geometry"]
            issues.append(key)
            common.clear()
        else:
            # Equivalent tips say nothing about the housing or its obstructions.
            specs, pairs = _screen(q.access, row, other, surroundings, gauge, counter)
            row["issues"] = [] if pairs and recipes == specs else ["recheck_profile_or_access"]
            if row["issues"]:
                issues.append(key)
                common.clear()
            common.intersection_update(pairs)
        del sample, other, surroundings
    if not common:
        issues.append("no_common_pair")
    return dict(status="hold", scope="retracted_cylinder_only", basis=q.basis,
                tip_length_mm=q.tip_length_mm, reference=ref, variants=variants, issues=issues,
                reused=aliases, evaluated_count=1+len(variants),
                reference_specs=recipes if ref["access"].get("bidirectional_deg") and not ref["counterhold"]["issues"] else {},
                common_pairs=[dict(rod_deg=a, nut_deg=b) for a, b in sorted(common)],
                saved_gauges_verified=bool(gauge is not None and ref["access"]["saved_verified"]
                                           and ref["counterhold"]["saved_verified"]),
                installed_access_verified=False, human_access_verified=False, torque_verified=False,
                production_release=False, purchase_authorized=False, motion_authorized=False)
