"""Re-evaluate a dedicated slot recess dimension on a separate trial plate."""
import re

from pydantic import Field, model_validator

from .annular_support import _cap
from .detailing import parameter_notes
from .errors import CadError
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .locator_pair import _seats, screen_locator_pair
from .rules import check_part
from .slot_layout import Allowance, Length, _d


class SlotBearing(Strict):
    """Flat annulus and worst-case radial losses at a directly seated head."""
    basis: str = Field(min_length=1, max_length=512, pattern=r"\S")
    outer_min_mm: Length = Field(description="头下保证平贴环面外径下限")
    inner_max_mm: Length = Field(description="头下保证平贴环面内径上限，含根部过渡")
    opening_loss_mm: Allowance = Field(description="窄槽单侧向外偏差及倒角合计上限")
    floor_loss_mm: Allowance = Field(description="沉槽外壁底部圆角等额外单侧损失，不含壁位误差")
    min_side_area_mm2: Length = Field(description="槽两侧各自要求的最小几何支承面积")

    @model_validator(mode="after")
    def annulus(self):
        if self.outer_min_mm <= self.inner_max_mm:
            raise ValueError("expected a positive flat annulus")
        return self


def _side_area(seat, hw, bearing):
    # Inscribe a disk in the recess, then discard the infinite strip enclosing
    # the narrow slot. The farther strip edge bounds the smaller of the two caps.
    outer = min(bearing.outer_min_mm/2, seat["diameter_at_contact_mm"]/2
                - hw.center_error_mm - hw.wall_error_mm - bearing.floor_loss_mm)
    inner = bearing.inner_max_mm/2
    strip = (seat["slot_width_mm"]/2 + seat["transverse_offset_mm"]
             + hw.center_error_mm + bearing.opening_loss_mm)
    if outer <= max(strip, inner):
        return 0.
    return max(0., _cap(outer, strip) - _cap(inner, strip))


class SlotRevision(Strict):
    drawing: DrawingSpec
    parameter: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    screw_code: str
    depths_mm: list[Length] = Field(min_length=1, max_length=24)
    min_web_mm: Length
    min_head_cover_mm: Allowance
    axial_margin_mm: Allowance
    bearing: SlotBearing | None = None

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.depths_mm)) != len(self.depths_mm):
            raise ValueError("duplicate trial depth")
        return self


def _isolated(base, witness, revision):
    key = revision.parameter
    part = resolve_part(base)
    group = next((h for h in part.holes if h.name == witness.base_slots), None)
    if not group or not group.slot or not isinstance(base.parameters.get(key), (int, float)):
        raise ValueError("expected a slot group and an independent numeric depth")
    seats = _seats(part, group)
    if None in seats or len({s[0] for s in seats}) != len(seats):
        raise ValueError("need one distinct matching recess per slot")
    names = {s[0] for s in seats}
    # Check the expression dependencies before changing any value. In particular
    # a round counterbore must not inherit the new recess depth.
    data = base.model_dump(mode="json")
    old = data["parameters"].pop(key)
    for feature in data["features"]:
        if feature.get("name") in names and feature.get("depth") == key:
            feature.pop("depth")
            names.remove(feature["name"])
        elif feature.get("name") == group.name:
            at = feature.pop("at", None)
            if not isinstance(at, str) or not re.search(rf"\b{key}\b", at):
                raise ValueError("slot entry must follow the depth parameter")
    if names or re.search(rf"\b{key}\b", str(data)):
        raise ValueError("expected isolated slot depth, shared or missing parameter")
    drawing = revision.drawing
    if drawing.model != base.name or not any("[[="+key+"]]" in note for note in drawing.notes):
        raise ValueError("drawing must reference the trial plate and its depth in a parameter note")
    return old, len(seats)


def plan_slot_revision(base, moving, base_bores, moving_bores, base_taps, moving_mounts, limits, witness, revision):
    hw = witness.hardware if witness else None
    if not hw or not hw.through_lengths:
        raise ValueError("slot revision requires through_lengths")
    req = hw.through_lengths
    screw = next((o for o in req.options if o.code == revision.screw_code), None)
    if screw is None:
        raise ValueError("unknown trial screw code")
    bearing = revision.bearing
    if bearing and (bearing.outer_min_mm > hw.head_max_mm
                    or bearing.inner_max_mm < max(hw.shank_max_mm, screw.root_mm or 0)):
        raise ValueError("bearing annulus inconsistent with head, shank or root")
    old, count = _isolated(base, witness, revision)
    trials = []
    selected = None
    for depth in sorted(revision.depths_mm, key=lambda d: (abs(_d(d)-_d(old)), d)):
        data = base.model_dump(mode="json")
        data["parameters"][revision.parameter] = depth
        data["name"] += "_SlotTrial"
        data["part_no"] += "-TRIAL"
        issues = set()
        row = dict(depth_mm=depth)
        if bearing:
            row["side_areas"] = []
            if screw.root_mm is None:
                issues.add("unknown_root")
        trials.append(row)
        try:
            spec = PartSpec.model_validate(data)
            resolved = resolve_part(spec)
            result = screen_locator_pair(spec, moving, base_bores, moving_bores, base_taps, moving_mounts, limits, witness)
            findings = check_part(resolved)
        except (CadError, ValueError) as exc:
            row.update(issues=["invalid_geometry"], detail=str(exc))
            continue
        if any(f["severity"] == "error" for f in findings):
            issues.add("part_rule_error")
        seen, stations, margins = set(), set(), []
        for match in result["candidates"]:
            check = match["slot_check"]
            if not check["supported"]:
                continue
            station = tuple(sorted(match["base_bore_indices"]))
            used = {axis["slot_indices"][0] for axis in check["axes"]}
            if station in stations or seen & used:
                issues.add("ambiguous_station")
            stations.add(station)
            seen.update(used)
            install = check["installation"]
            if "axial" not in install:
                issues.add("unresolved_recess")
                continue
            issues.update(install["issues"])
            option = next(o for o in install["axial"]["options"] if o["code"] == revision.screw_code)
            issues.update(option["issues"])
            for seat, axis in zip(install["recesses"], check["axes"], strict=True):
                if bearing:
                    area = _side_area(seat, hw, bearing)
                    row["side_areas"].append(dict(recess=seat["recess"], axis_mm=axis["axis_mm"],
                                                  lower_mm2=area))
                    if area < bearing.min_side_area_mm2:
                        issues.add("side_support")
                if (screw.root_mm is not None
                        and seat["shank_margin_mm"] <= (screw.root_mm-hw.shank_max_mm)/2+1e-7):
                    issues.add("root_clearance")
                if abs(seat["flush_height_mm"]-depth) > 1e-7:
                    issues.add("depth_not_applied")
                if seat["nominal_grip_mm"]-req.grip_error_mm < revision.min_web_mm-1e-7:
                    issues.add("thin_web")
                if seat["head_setback_min_mm"] < revision.min_head_cover_mm-1e-7:
                    issues.add("head_cover")
            margins.extend([_d(option["overlap_min_mm"])-_d(req.min_overlap_mm),
                            _d(option["exit_reserve_min_mm"])-_d(req.min_tip_reserve_mm),
                            _d(option["runout_margin_mm"])])
        if len(stations) != result["station_count"] or len(seen) != count:
            issues.add("incomplete_station_coverage")
        if margins:
            row["axial_margin_mm"] = float(min(margins))
            if min(margins) < _d(revision.axial_margin_mm):
                issues.add("axial_margin")
        row.update(issues=sorted(issues), stations=len(stations), slots=len(seen))
        if not issues and selected is None:
            drawing = revision.drawing.for_trial(spec.name, "AI 试算件，仅供复核，禁止投产。")
            selected = dict(depth_mm=depth, screw_code=revision.screw_code,
                            root_diameter_known=screw.root_mm is not None,
                            part_spec=spec.model_dump(mode="json", exclude_none=True),
                            drawing_spec=DrawingSpec.model_validate(drawing.model_dump()).model_dump(
                                mode="json", exclude_none=True),
                            notes=parameter_notes(drawing.notes, resolved.parameters), findings=findings)
    return dict(original_depth_mm=old, trials=trials, selected=selected, production_release=False,
                bearing=bearing.model_dump() if bearing else None)
