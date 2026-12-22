"""Recheck a fixed slotted plate against measured, simplified hardware samples."""
import math
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .indexed_joint import evaluate_joint, fit_joint
from .indexed_mount import IndexedMount, plan_indexed_mount
from .indexed_preload import IndexedLoading, screen_indexed_loads
from .ring_plate import RingFile
from .slot_layout import Allowance, Length, Position
from .through_fastening import End


class WasherVariant(_Input):
    basis: Label
    land_min_mm: Length = Field(description="外缘扣除倒角、外径公差后的最小承压直径")
    od_max_mm: Length
    bore_min_mm: Length
    bore_max_mm: Length
    relief_max_mm: Length
    runout_mm: Allowance
    thickness_mm: Length
    thickness_error_mm: Allowance

    @model_validator(mode="after")
    def dimensions(self):
        if (not self.bore_min_mm <= self.bore_max_mm <= self.relief_max_mm < self.land_min_mm <= self.od_max_mm
                or self.thickness_error_mm >= self.thickness_mm):
            raise ValueError("invalid replacement washer limits")
        return self


class NutVariant(_Input):
    basis: Label
    nominal_diameter_mm: Length
    pitch_mm: Length
    end: End
    thread_loss_mm: Allowance


class HardwareVariants(_Input):
    basis: Label = Field(description="声明螺钉公称直径和螺距的依据，光杆模型不能确认螺纹")
    nominal_diameter_mm: Length
    pitch_mm: Length
    washers: dict[Label, WasherVariant] = Field(default_factory=dict, max_length=12)
    nuts: dict[Label, NutVariant] = Field(default_factory=dict, max_length=12)

    @model_validator(mode="after")
    def identifiers(self):
        if not self.washers and not self.nuts:
            raise ValueError("supply at least one replacement")
        if "STEP" in self.washers or "STEP" in self.nuts:
            raise ValueError("STEP is reserved for measured samples")
        return self


class DeviceSource(RingFile):
    provenance: Literal["supplier", "project", "reconstruction"]
    basis: Label = Field(description="型号、版次和几何来源。重建件仅用于检验假设")
    valve_outward: list[Position] | None = Field(default=None, min_length=3, max_length=3,
                                                description="阀体 STEP 坐标系中背离安装板的单位法向，提供后分方向检查工具")

    @model_validator(mode="after")
    def direction(self):
        if self.valve_outward is not None and abs(math.hypot(*self.valve_outward)-1.) > 1e-7:
            raise ValueError("expected a unit valve outward direction")
        return self


class IndexedSamples(_Input):
    basis: Label = Field(description="样本选择及偏差取值依据，样本只作替代试算")
    layout: IndexedMount
    cap: RingFile
    washer: RingFile
    nut: RingFile
    device: DeviceSource | None = None
    od_error_mm: Allowance = Field(description="平垫外径双向偏差绝对值")
    bore_error_mm: Allowance = Field(description="平垫内孔双向偏差绝对值")
    variants: HardwareVariants | None = None
    loading: IndexedLoading | None = None

    @model_validator(mode="after")
    def sources(self):
        if self.layout.fastening is None:
            raise ValueError("supply the original fastening limits")
        sources = [self.cap, self.washer, self.nut] + ([self.device] if self.device else [])
        if len({f.sha256 for f in sources}) != len(sources):
            raise ValueError("use distinct cap, washer and nut STEP solids")
        if self.variants and abs(self.variants.nominal_diameter_mm-self.layout.shank_max_mm) > 1e-6:
            raise ValueError("declared thread family must match the shank envelope")
        return self


def _substitute(q, cap, washer, nut):
    base = q.layout
    layout = base.model_dump()
    j = layout["fastening"]
    if not j["shank_min_mm"]-1e-6 <= cap["shank_mm"] <= base.shank_max_mm+1e-6:
        raise ValueError("sample shank outside the declared family")
    if nut["bore_mm"] > cap["shank_mm"]+1e-6:
        raise ValueError("sample nut bore exceeds the shank diameter")
    matched = {key: k for key, k in j["options"].items()
               if abs(k["length_mm"]-cap["length_mm"]) <= k["length_error_mm"]+1e-6}
    if not matched:
        raise ValueError("no under-head length matches the sample")
    # Re-centre the sensitivity trial. Never transfer supplier qualifications,
    # approvals, prices or physical thread evidence to a different sample.
    for k in matched.values():
        k.update(length_mm=cap["length_mm"], safety="unknown", total_cost_minor=None,
                 tip_loss_max_mm=max(k["tip_loss_max_mm"], cap["tip_chamfer_mm"]))
    j.update(options=matched, interface_confirmed=False, thread_confirmed=False,
             washer_thickness_mm=washer["height_mm"], washer_bore_min_mm=washer["inner_mm"]-q.bore_error_mm,
             washer_bore_max_mm=washer["inner_mm"]+q.bore_error_mm)
    j["washer_relief_max_mm"] = max(j["washer_relief_max_mm"], j["washer_bore_max_mm"])
    layout.update(washer_land_min_mm=washer["outer_mm"]-q.od_error_mm,
                  washer_od_max_mm=washer["outer_mm"]+q.od_error_mm)
    first, last = nut["lands"]
    for end, height, diameter, bearing, relief in (
            (j["head"], cap["head_height_mm"], cap["head_diameter_mm"],
             cap["head_diameter_mm"], cap["shank_mm"]),
            (j["nut"], math.dist(first["center_mm"], last["center_mm"]), nut["envelope_mm"],
             min(first["outer_mm"], last["outer_mm"]), max(first["inner_mm"], last["inner_mm"]))):
        end.update(height_mm=height, diameter_max_mm=max(end["diameter_max_mm"], diameter),
                   bearing_min_mm=min(end["bearing_min_mm"], bearing),
                   relief_max_mm=max(end["relief_max_mm"], relief))
    return IndexedMount.model_validate(layout)


def _group(items):
    # Preserve provenance even if two catalogues have identical dimensional limits.
    groups = {}
    for name, part in items.items():
        signature = part.model_dump_json(exclude={"basis"})
        groups.setdefault(signature, (part, []))[1].append(name)
    return [(None, ["STEP"]), *groups.values()]


def _replace(layout, washer, nut):
    # Only these fields may change. Retain the plate, the slots and the
    # measured screw, including its thread-start and tip allowances.
    data = layout.model_dump()
    j = data["fastening"]
    if washer:
        data.update(washer_land_min_mm=washer.land_min_mm, washer_od_max_mm=washer.od_max_mm)
        j.update(washer_bore_min_mm=washer.bore_min_mm, washer_bore_max_mm=washer.bore_max_mm,
                 washer_relief_max_mm=washer.relief_max_mm, washer_runout_mm=washer.runout_mm,
                 washer_thickness_mm=washer.thickness_mm, washer_thickness_error_mm=washer.thickness_error_mm)
    if nut:
        j.update(nut=nut.end.model_dump(), nut_thread_loss_mm=nut.thread_loss_mm)
    return IndexedMount.model_validate(data)


def _range(j, k, row):
    # Increasing the valve grip by d shifts both tail bounds by -d.
    # This is necessary for axial fit only. A new seat changes access and
    # adjacent geometry, which must be checked again at the new position.
    short, long = row["tail_mm"]
    lower = max(long-j.max_tail_mm, long-j.socket_depth_mm+j.tool_gap_mm,
                k.first_full_max_mm-row["stack_mm"][0])
    upper = short-max(j.min_tail_mm, k.tip_loss_max_mm)
    return [j.valve_grip_mm+lower, j.valve_grip_mm+upper]


def _viable(rows):
    return [dict(washers=row["washers"], nuts=row["nuts"], option=name)
            for row in rows for name, opt in row["options"].items() if not opt["issues"]]


def _combinations(v, layout, tracks, size, baseline):
    rows = []
    washers, nuts = _group(v.washers), _group(v.nuts)
    for washer, wnames in washers:
        for nut, nnames in nuts:
            if not washer and not nut:
                continue
            item = dict(washers=wnames, nuts=nnames, issues=[], options={})
            rows.append(item)
            if nut and (nut.nominal_diameter_mm != v.nominal_diameter_mm or nut.pitch_mm != v.pitch_mm):
                item["issues"].append("thread_family")
                continue
            try:
                changed = _replace(layout, washer, nut)
            except ValidationError as exc:
                item["issues"].append("invalid_replacement_limits")
                item["reason"] = exc.errors(include_input=False)[0]["msg"]
                continue
            # The room corridors depend only on the unchanged station,
            # pivot, grip, plate and neighbours. Tool fit is rechecked per end.
            result = evaluate_joint(changed, tracks, size, baseline["corridors"])
            j = changed.fastening
            item["min_lip_mm"] = min(t["lip_mm"] for t in result["washer"]["tracks"])
            for name, row in result["options"].items():
                margins = row["margins_mm"]
                item["options"][name] = dict(
                    valve_side={k: row["sides"]["valve"][k] for k in ("end", "radius_mm", "depth_mm")},
                    issues=row["issues"], at_limit=[k for k, gap in margins.items() if abs(gap) <= 1e-9],
                    margins_mm=margins, tail_mm=row["tail_mm"], usable_nut_thread_mm=row["usable_nut_thread_mm"],
                    nominal_grip_for_tail_and_start_mm=_range(j, j.options[name], row))
    return dict(status="hold", inputs=v.model_dump(), combinations=rows,
                unchecked_stations=baseline["unchecked_stations"], thread_verified=False,
                geometry_only=_viable(rows),
                purchase_authorized=False, production_release=False, motion_authorized=False)


def _device_check(q, measured):
    """Find the two coaxial mouth pairs without selecting a convenient face or direction."""
    if measured["sha256"] != q.device.sha256:
        raise ValueError("device digest mismatch")
    layout = q.layout
    j = layout.fastening
    eps = 1e-5
    rows = measured["bores"]
    candidates = []
    for i, first in enumerate(rows):
        a, b = first["ends"]
        for k in range(i+1, len(rows)):
            second = rows[k]
            c, d = second["ends"]
            if math.dist(a["outward"], c["outward"]) > 1e-7:
                c, d = d, c
            if math.dist(a["outward"], c["outward"]) > 1e-7:
                continue
            delta = [x-y for x, y in zip(a["center_mm"], c["center_mm"], strict=True)]
            offset = sum(x*y for x, y in zip(delta, a["outward"], strict=True))
            pitch = math.sqrt(max(0., math.hypot(*delta)**2-offset**2))
            if abs(pitch-layout.mount.hole_pitch_mm) > eps:
                continue
            pair = first, second
            problems = []
            if any(not layout.valve_bore_min_mm-eps <= r["bore_mm"] <= j.valve_opening_max_mm+eps for r in pair):
                problems.append("bore")
            if abs(offset) > eps or abs(first["grip_mm"]-second["grip_mm"]) > eps:
                problems.append("noncoplanar")
            if any(abs(r["grip_mm"]-j.valve_grip_mm) > j.valve_grip_error_mm+eps for r in pair):
                problems.append("grip")
            if min(e["land_diameter_mm"] for e in (a, b, c, d)) < j.valve_land_min_mm-eps:
                problems.append("land")
            # Only the free side can be checked by a coaxial tool sweep.
            # The plate side still requires a continuous flat interface.
            direction = q.device.valve_outward
            if direction is not None:
                if all(math.dist(direction, e["outward"]) <= 1e-7 for e in (a, c)):
                    plate_ends = b, d
                elif all(math.dist(direction, e["outward"]) <= 1e-7 for e in (b, d)):
                    plate_ends = a, c
                else:
                    problems.append("valve_orientation")
                    plate_ends = ()
            else:
                plate_ends = a, b, c, d
            if any(e["inset_from_extent_mm"] > eps for e in plate_ends):
                problems.append("seat_access_review")
            candidates.append(dict(bores=[i, k], pitch_mm=pitch, issues=problems))
    matches = [c for c in candidates if not c["issues"]]
    issues = [] if len(matches) == 1 else ["ambiguous_pair" if matches else "no_matching_pair"]
    return dict(provenance=q.device.provenance, basis=q.device.basis, measurement=measured,
                candidates=candidates, issues=issues, interface_confirmed=False)


def _tool_paths(q, check, trial, variants, probe):
    """Check only the unique matching pair. Never use tool fit to break a tie."""
    pair, = [c for c in check["candidates"] if not c["issues"]]
    bores = check["measurement"]["bores"]
    seats = [next(e for e in bores[i]["ends"] if math.dist(e["outward"], q.device.valve_outward) <= 1e-7)
             for i in pair["bores"]]
    cache = {}
    paths = check["valve_paths"] = []
    check["valve_outward"] = q.device.valve_outward

    def screen(row, side):
        # Side radius already includes the lateral position loss. Distinguish
        # the basic tool cylinder from its expanded clearance envelope.
        radius = side["radius_mm"]-q.layout.position_loss_mm
        reserve = q.layout.position_loss_mm+q.layout.fastening.tool_gap_mm
        key = (radius, reserve, side["depth_mm"])
        if key not in cache:
            results = [probe(s, *key) for s in seats]
            cache[key] = len(paths)
            paths.append(dict(radius_mm=radius, radial_allowance_mm=reserve, depth_mm=side["depth_mm"],
                              paths=results, scope="device_only"))
        row["valve_path_index"] = cache[key]
        if any(p["status"] != "clear" for p in paths[cache[key]]["paths"]):
            row["issues"].append("valve_tool_path")

    for row in trial["options"].values():
        screen(row, row["sides"]["valve"])
    trial["geometry_only"] = [n for n, r in trial["options"].items() if not r["issues"]]
    if variants:
        for item in variants["combinations"]:
            for row in item["options"].values():
                screen(row, row["valve_side"])
        variants["geometry_only"] = _viable(variants["combinations"])


def _loading(q, layout, tracks, size, trial, variants):
    def resolve_option(process):
        key = process.option
        if key not in trial["options"]:
            raise ValueError("process must refer to an option matching the measured screw")
        w, n = process.washer, process.nut
        if w == n == "STEP":
            row = trial["options"][key]
            return row, trial["washer"]["tracks"], row["issues"]
        item = next((c for c in variants["combinations"] if w in c["washers"] and n in c["nuts"]), None) if variants else None
        if item is None:
            raise ValueError("unknown washer or nut in preload process")
        if item["issues"]:
            return None, None, item["issues"]
        # Reconstruct this combination's bearing surfaces. Use the final
        # exclusion list, including the device and tool path checks.
        changed = _replace(layout, q.variants.washers.get(w), q.variants.nuts.get(n))
        joint = evaluate_joint(changed, tracks, size, trial["corridors"])
        return joint["options"][key], joint["washer"]["tracks"], item["options"][key]["issues"]

    return screen_indexed_loads(layout, q.loading, resolve_option)


def check_samples(q, cap, washer, nut, *, device=None, device_probe=None):
    if nut.get("role") != "nut":
        raise ValueError("expected an external hex nut")
    if (device is None) != (q.device is None):
        raise ValueError("device source and seat measurement must be supplied together")
    check = _device_check(q, device) if device is not None else None
    original = plan_indexed_mount(q.layout)
    if not original["plate"]:
        raise ValueError("resolve the original plate before substituting hardware")
    layout = _substitute(q, cap, washer, nut)
    size = next(row for row in original["candidates"] if row["width_mm"] == original["selected_width_mm"])
    # Changing the hardware must not quietly resize the manufactured stock or slots.
    trial = fit_joint(layout, original["tracks"], size)
    j = layout.fastening
    support = trial["washer"]
    lip = min(t["lip_mm"] for t in support["tracks"])
    edge = min(t["edge_gap_mm"] for t in support["tracks"])
    adjacent = min(t["neighbor_slot_gap_mm"] for t in support["tracks"])
    pair = layout.mount.hole_pitch_mm - 2*(support["envelope_mm"]+layout.position_loss_mm)
    # Necessary limits only. A change to the washer or nut needs a new
    # bearing, withdrawal, thread and load check, even inside these limits.
    limits = dict(washer_od_for_lip_mm=washer["outer_mm"]+2*(layout.lip_mm-lip),
                  washer_od_ceiling_mm=washer["outer_mm"]+min(2*(edge-layout.gap_mm),
                                                              2*(adjacent-layout.gap_mm), pair-layout.gap_mm),
                  nut_height_for_thread_mm=j.min_full_thread_mm+j.nut_thread_loss_mm+j.nut.height_error_mm,
                  combined_height_for_tail_mm={})
    for key, row in trial["options"].items():
        k = j.options[key]
        combined = j.nut.height_mm+j.washer_thickness_mm
        short, long = row["tail_mm"]
        limits["combined_height_for_tail_mm"][key] = [
            combined+long-min(j.max_tail_mm, j.socket_depth_mm-j.tool_gap_mm),
            combined+short-max(j.min_tail_mm, k.tip_loss_max_mm)]
    variants = _combinations(q.variants, layout, original["tracks"], size, trial) if q.variants else None
    if check and not check["issues"] and q.device.valve_outward is not None:
        if device_probe is None:
            raise ValueError("oriented seat checks require a device sweep")
        _tool_paths(q, check, trial, variants, device_probe)
    if check and check["issues"]:
        # Preserve arithmetic for diagnosis but exclude all options from the geometry shortlist.
        trial["geometry_only"] = []
        groups = [trial]
        if variants:
            variants["geometry_only"] = []
            groups.extend(variants["combinations"])
        for group in groups:
            for row in group["options"].values():
                row["issues"].append("unresolved_device_seats")
    strength = _loading(q, layout, original["tracks"], size, trial, variants) if q.loading else None
    return dict(status="hold", production_release=False, purchase_authorized=False, motion_authorized=False,
                loading=strength,
                variants=variants, device_check=check,
                samples=dict(cap=cap, washer=washer, nut=nut), basis=q.basis, fixed_plate=original["plate"]["part"],
                width_mm=size["width_mm"], original=original["fastening"], trial=trial, necessary_limits=limits,
                trial_fastening=j.model_dump(), od_error_mm=q.od_error_mm, bore_error_mm=q.bore_error_mm,
                pending=["part_identity_and_supply_tolerances", "physical_threads_and_effective_shank",
                         "tool_engagement_and_torque", "load_and_locking", "device_support_and_clearance"])
