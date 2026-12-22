"""Compare exact interference records with fixed round gauges in a moving plate."""
import math
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .ir.assembly_resolve import apply, invert_rigid, same_frame
from .ir.common import Strict
from .joint_loads import Row, Vector
from .joint_preload import Positive, Source
from .screw_readback import ScrewHit
from .slot_travel import _outside_segment, common_slot_travel
from .stepped_joint import _dot, _rigid_matrix, _unit

Matrix = tuple[Row, Row, Row, Row]
_TOL = 1e-6


class SlotGauge(Strict):
    rod: Source
    midpoint_mm: Vector = Field(description="槽入口面两端圆心的中点，板局部坐标")
    width_mm: Positive
    center_distance_mm: Positive
    rod_diameter_mm: Positive
    ends_mm: tuple[Vector, Vector] = Field(description="等径圆柱段两端圆心，杆局部坐标，排除倒角")


class SlotPartIdentity(Strict):
    configuration: Source
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SlotObservation(Strict):
    name: Source
    parts: dict[Source, SlotPartIdentity] | None = Field(None, max_length=1024)
    transforms_mm: dict[Source, Matrix] = Field(min_length=2, max_length=1024)
    method: Literal["exact"]
    count: int = Field(strict=True, ge=0)
    hits: list[ScrewHit] = Field(max_length=4096)
    unconfirmed_count: int = Field(strict=True, ge=0)


class SlotReadback(Strict):
    basis: Source
    probe_margin_mm: Positive | None = Field(None, description="生成安装位、两端界内、接触和界外的七姿态试验。仅限虚拟装配")
    plate: Source
    axis: Vector
    inward: Vector
    thickness_mm: Positive
    slots: list[SlotGauge] = Field(min_length=1, max_length=256)
    observations: list[SlotObservation] = Field(min_length=1, max_length=64, description="首项为安装零位")

    @model_validator(mode="after")
    def frames(self):
        if abs(_dot(_unit(self.axis), _unit(self.inward))) > 1e-8:
            raise ValueError("slot axis must lie in the entry plane")
        names = {self.plate, *(s.rod for s in self.slots)}
        if len(names) != 1 + len(self.slots):
            raise ValueError("slot gauges require distinct occurrences")
        if len({p.name for p in self.observations}) != len(self.observations):
            raise ValueError("duplicate observation name")
        identities = self.observations[0].parts
        for p in self.observations:
            if p.parts != identities or (p.parts is not None and p.parts.keys() != p.transforms_mm.keys()):
                raise ValueError("part digest, configuration or occurrence set changed between observations")
            if not names <= p.transforms_mm.keys() or p.count != len(p.hits):
                raise ValueError("incomplete transforms or hit list")
            if any(a == b for a, b in (h.components for h in p.hits)):
                raise ValueError("invalid interference pair")
            for matrix in p.transforms_mm.values():
                _rigid_matrix(matrix)
        return self


def _delta(x, y):
    return [a-b for a, b in zip(x, y)]


def _geometry(req, frames):
    inverse = invert_rigid(frames[req.plate])
    rows, offsets_in_plane = [], []
    for s in req.slots:
        offsets = [_delta(apply(inverse, apply(frames[s.rod], p)), s.midpoint_mm) for p in s.ends_mm]
        depths = [_dot(v, req.inward) for v in offsets]
        planar = [_delta(v, [d*n for n in req.inward]) for v, d in zip(offsets, depths)]
        if (min(depths) > _TOL or max(depths) < req.thickness_mm - _TOL
                or math.dist(*planar) > _TOL):
            raise ValueError(f"{s.rod} must be normal and span the full slot")
        offsets_in_plane.append(planar[0])
        axial = _dot(planar[0], req.axis)
        lateral = math.dist(planar[0], [axial*a for a in req.axis])
        rows.append(dict(width_mm=s.width_mm, center_distance_mm=s.center_distance_mm,
                         rod_diameter_mm=s.rod_diameter_mm, axial_offset_mm=round(axial, 9),
                         transverse_offset_mm=round(lateral, 9)))
    return rows, offsets_in_plane


def _fixed_hits(req, obs, case):
    """Index only unambiguous, located pairs between fixed parts."""
    indexed, unresolved = {}, []
    for i in case["other_hit_indices"]:
        hit = obs.hits[i]
        key = tuple(sorted(hit.components))
        if (req.plate in key or hit.centroid_mm is None
                or any(name not in obs.transforms_mm for name in key)):
            unresolved.append(i)
        else:
            indexed.setdefault(key, []).append(i)
    for key in list(indexed):
        if len(indexed[key]) != 1:
            unresolved.extend(indexed.pop(key))
    return {key: ids[0] for key, ids in indexed.items()}, sorted(unresolved)


def _trial_plan(req, cases, lo, hi):
    """Seven discrete checks, with the installed pose as the sole placement datum."""
    margin = req.probe_margin_mm
    positions = {"installed": 0., "lower_inside": lo+margin, "lower_contact": lo,
                 "lower_outside": lo-margin, "upper_inside": hi-margin, "upper_contact": hi,
                 "upper_outside": hi+margin}
    if min(margin, -lo-margin, hi-margin) <= 2*_TOL:
        raise ValueError("margin must separate installed, inside, contact and outside on both sides")
    zero = req.observations[0]
    base = zero.transforms_mm
    plate = base[req.plate]
    baseline, _ = _fixed_hits(req, zero, cases[0])
    for obs, case in zip(req.observations, cases):
        changed = {name for name in base.keys() & obs.transforms_mm.keys() if name != req.plate
                   and not same_frame(base[name], obs.transforms_mm[name], _TOL)}
        changed.update(base.keys() ^ obs.transforms_mm.keys())
        actual, unresolved = _fixed_hits(req, obs, case)
        unmatched = set(baseline.values())
        for pair, i in actual.items():
            j = baseline.get(pair)
            hit = obs.hits[i]
            if (j is None or changed.intersection(pair)
                    or not math.isclose(hit.volume_mm3, zero.hits[j].volume_mm3, rel_tol=1e-6, abs_tol=1e-7)
                    or math.dist(hit.centroid_mm, zero.hits[j].centroid_mm) > _TOL):
                unresolved.append(i)
            else:
                unmatched.remove(j)
        case.update(changed_fixed_instances=sorted(changed), unmatched_hit_indices=sorted(unresolved),
                    unmatched_installed_indices=sorted(unmatched))
    consistent = all(not c["changed_fixed_instances"] and not c["unmatched_hit_indices"]
                     and not c["unmatched_installed_indices"] for c in cases)
    targets = []
    for role, shift in positions.items():
        frames = [list(row) for row in plate]
        for row in frames[:3]:
            row[3] += shift * _dot(row[:3], req.axis)
        found = [c for c in cases if abs(c["plate_shift_mm"] - shift) <= _TOL]
        outside = role.endswith("_outside")
        ok = found and all(c["matches"] and any(r["expected_mm3"] > 0 for r in c["slots"]) == outside
                           for c in found)
        targets.append(dict(role=role, plate_shift_mm=shift, plate_transform_mm=frames,
                            expected_interference=outside, observations=[c["name"] for c in found],
                            status="missing" if not found else "matched" if ok else "mismatch"))
    missing = [t["role"] for t in targets if t["status"] == "missing"]
    return dict(plate=req.plate, targets=targets, missing=missing, virtual_only=True,
                fixed_context_consistent=consistent, identities_supplied=zero.parts is not None,
                complete=consistent and zero.parts is not None and all(c["matches"] for c in cases)
                and all(t["status"] == "matched" for t in targets))


def check_slot_readback(req: SlotReadback) -> dict:
    base = req.observations[0].transforms_mm
    initial, _ = _geometry(req, base)
    travel = common_slot_travel(initial)
    if not travel["zero_feasible"]:
        raise ValueError("first observation must be an installed fit")
    lo, hi = [-v for v in reversed(travel["interval_mm"])]
    inverse = invert_rigid(base[req.plate])
    rods = {s.rod for s in req.slots}
    cases, covered = [], set()
    for p in req.observations:
        frames = p.transforms_mm
        plate = frames[req.plate]
        if (any(not same_frame(base[r], frames[r], _TOL) for r in rods)
                or any(math.dist(a[:3], b[:3]) > 1e-8 for a, b in zip(plate, base[req.plate]))):
            raise ValueError(f"{p.name} changed a fixed gauge or plate orientation")
        offset = apply(inverse, [row[3] for row in plate[:3]])
        shift = round(_dot(offset, req.axis), 9)
        if math.dist(offset, [shift*a for a in req.axis]) > _TOL:
            raise ValueError(f"{p.name} contains off-axis motion")
        measured, offsets = _geometry(req, frames)
        pairs = {rod: [] for rod in rods}
        for i, hit in enumerate(p.hits):
            a, b = hit.components
            if a == req.plate and b in pairs:
                pairs[b].append(i)
            elif b == req.plate and a in pairs:
                pairs[a].append(i)
        rows, used = [], set()
        for slot, dims, v in zip(req.slots, measured, offsets):
            axial = Decimal(str(dims["axial_offset_mm"]))
            lateral = Decimal(str(dims["transverse_offset_mm"]))
            if lateral * 2 > Decimal(str(slot.width_mm)) - Decimal(str(slot.rod_diameter_mm)):
                raise ValueError(f"{slot.rod} violates lateral clearance")
            half = Decimal(str(slot.center_distance_mm)) / 2
            over = max(Decimal(0), abs(axial) - half)
            volume, scale = _outside_segment(Decimal(str(slot.rod_diameter_mm))/2,
                                             Decimal(str(slot.width_mm))/2,
                                             (over*over + lateral*lateral).sqrt(),
                                             Decimal(str(req.thickness_mm)))
            expected = None
            if volume:
                end = math.copysign(float(half), axial)
                local = [m + end*a + scale*(u-end*a) + n*req.thickness_mm/2
                         for m, a, u, n in zip(slot.midpoint_mm, req.axis, v, req.inward)]
                expected = apply(plate, local)
            ids = pairs[slot.rod]
            used.update(ids)
            issues = []
            if len(ids) != int(volume > 0):
                issues.append("hit_count")
            elif ids:
                hit = p.hits[ids[0]]
                if not math.isclose(hit.volume_mm3, volume, rel_tol=1e-6, abs_tol=1e-7):
                    issues.append("volume")
                if hit.centroid_mm is None:
                    issues.append("missing_centroid")
                elif math.dist(hit.centroid_mm, expected) > _TOL:
                    issues.append("centroid_location")
            rows.append(dict(rod=slot.rod, expected_mm3=volume, expected_centroid_mm=expected,
                             hit_indices=ids, issues=issues))
        matched = not p.unconfirmed_count and not any(r["issues"] for r in rows)
        if matched:
            outside = any(row["expected_mm3"] > 0 for row in rows)
            if outside and shift < lo - _TOL:
                covered.add("lower_outside")
            if outside and shift > hi + _TOL:
                covered.add("upper_outside")
            if not outside and lo + _TOL < shift < -_TOL:
                covered.add("lower_inside")
            if not outside and _TOL < shift < hi - _TOL:
                covered.add("upper_inside")
        cases.append(dict(name=p.name, plate_shift_mm=shift, matches=matched, slots=rows,
                          unconfirmed_count=p.unconfirmed_count,
                          other_hit_indices=sorted(set(range(p.count)) - used)))
    missing = sorted({"lower_inside", "lower_outside", "upper_inside", "upper_outside"} - covered)
    result = dict(geometry_only=True, production_release=False, plate_interval_mm=[lo, hi],
                  part_identities_supplied=req.observations[0].parts is not None,
                  observed_slots_match=all(c["matches"] for c in cases),
                  missing_probes=missing, observations=cases)
    if req.probe_margin_mm is not None:
        result["trial_plan"] = _trial_plan(req, cases, lo, hi)
    return result
