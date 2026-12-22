"""Straight axial installation through a stepped seat, with an annular end stop."""
import math
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .axial_insertion import InsertionBand, _dec, _sweep
from .ir.common import Strict

Positive = Annotated[float, Field(gt=0, le=100000)]
Loss = Annotated[float, Field(ge=0, le=100000)]


class PilotFit(Strict):
    entry_bore_max_mm: Positive
    radial_play_limit_mm: Positive
    entry_chamfer_max_mm: Loss
    minimum_engagement_mm: Positive


class ShoulderClearance(Strict):
    pilot: PilotFit | None = None
    root_radius_max_mm: Positive
    entry_chamfer_min_mm: Loss


class InsertSeat(Strict):
    shoulder: ShoulderClearance | None = None
    basis: str = Field(min_length=1, max_length=300, pattern=r"\S")
    stop_face: Literal["low_x", "high_x"]
    min_bore: list[InsertionBand] = Field(min_length=1, max_length=32)
    flat_inner_max_mm: Positive
    flat_outer_min_mm: Positive
    max_axis_offset_mm: Loss
    outer_diameter_gain_mm: Loss
    flange_edge_loss_mm: Loss
    required_radial_gap_mm: Positive
    required_support_mm2: float = Field(gt=0, le=1e11)

    @model_validator(mode="after")
    def check_face(self):
        if any(a.end_mm != b.start_mm for a, b in zip(self.min_bore, self.min_bore[1:])):
            raise ValueError("seat_bore_not_contiguous")
        entry = self.min_bore[0 if self.stop_face == "low_x" else -1]
        if not entry.diameter_mm <= self.flat_inner_max_mm < self.flat_outer_min_mm:
            raise ValueError("seat_flat_diameters")
        if self.shoulder:
            cut = _dec(self.shoulder.entry_chamfer_min_mm)
            length = _dec(entry.end_mm)-_dec(entry.start_mm)
            if max(cut, _dec(self.shoulder.root_radius_max_mm)) >= length:
                raise ValueError("seat_corner_exceeds_entry_band")
            if _dec(entry.diameter_mm)+2*cut > _dec(self.flat_inner_max_mm):
                raise ValueError("seat_chamfer_exceeds_flat_boundary")
            if pilot := self.shoulder.pilot:
                if pilot.entry_bore_max_mm < entry.diameter_mm or _dec(pilot.entry_chamfer_max_mm) < cut:
                    raise ValueError("seat_reversed_pilot_limits")
                if _dec(pilot.entry_bore_max_mm)+2*_dec(pilot.entry_chamfer_max_mm) > _dec(self.flat_inner_max_mm):
                    raise ValueError("seat_pilot_exceeds_flat_boundary")
        return self


def _shoulder(outer, seat):
    low = seat.stop_face == "low_x"
    x = seat.min_bore[0].start_mm if low else seat.min_bore[-1].end_mm
    for a, b in zip(outer, outer[1:]):
        if a.end_mm == x:
            flange, neck = (a, b) if low else (b, a)
            if flange.diameter_mm > neck.diameter_mm:
                return x, flange, neck
    raise ValueError("seat_requires_aligned_flange_shoulder")


def seat_review(req):
    seat = req.seat
    x, flange, neck = _shoulder(req.outer, seat)
    offset, gain = _dec(seat.max_axis_offset_mm), _dec(seat.outer_diameter_gain_mm)
    required = _dec(seat.required_radial_gap_mm)
    rows = [("seat", "X", 0, b.start_mm, b.end_mm, b.diameter_mm, b.diameter_mm) for b in seat.min_bore]
    limits = {b.diameter_mm: Decimal(0) for b in seat.min_bore}
    paths = {}
    for side in ("low_x", "high_x"):
        sweep = _sweep(req.outer, rows, limits, side == "low_x")
        worst = sweep["critical"]
        band = req.outer[worst["profile_index"]]
        hole = seat.min_bore[worst["bore_index"]]
        gap = (_dec(hole.diameter_mm)-_dec(band.diameter_mm)-gain)/2-offset
        paths[side] = dict(travel_mm=sweep["travel_mm"], critical_pair=worst,
                           worst_radial_gap_mm=float(gap), gap_margin_mm=float(gap-required), path_clear=gap >= required,
                           required_min_bore_at_pair_mm=float(_dec(band.diameter_mm)+gain+2*(offset+required)))
    # Guaranteed full circle in the insert frame, excluding both edge losses.
    edge = _dec(seat.flange_edge_loss_mm)
    neck_radius = (_dec(neck.diameter_mm)+gain)/2
    root = _dec(seat.shoulder.root_radius_max_mm) if seat.shoulder else Decimal(0)
    inner = max(neck_radius+max(edge, root), _dec(seat.flat_inner_max_mm)/2+offset)
    outer = min((_dec(flange.diameter_mm)-_dec(req.outer_diameter_loss_mm))/2-edge,
                _dec(seat.flat_outer_min_mm)/2-offset)
    width = max(Decimal(0), outer-inner)
    area = math.pi*float(width*(inner+outer))
    issues = []
    if not paths[seat.stop_face]["path_clear"]:
        issues.append("seat_installation_gap")
    if area < seat.required_support_mm2:
        issues.append("seat_annular_support")
    corner = {}
    if seat.shoulder:
        entry = seat.min_bore[0 if seat.stop_face == "low_x" else -1]
        cut = _dec(seat.shoulder.entry_chamfer_min_mm)
        # For depth z the circular root is bounded by max(R-z, 0).
        # Subtracting it from the 45-degree mouth relief max(C-z, 0)
        # gives the minimum at z=0 or beyond both features.
        base = _dec(entry.diameter_mm)/2-neck_radius-offset
        gap = base+min(Decimal(0), cut-root)
        tail = _dec(req.locator_chamfer.maximum_mm) if req.locator_chamfer else Decimal(0)
        straight = _dec(neck.end_mm)-_dec(neck.start_mm)-root-tail
        if straight <= 0:
            issues.append("seat_root_consumes_neck")
        if gap < required:
            issues.append("seat_root_gap")
        corner["shoulder_review"] = dict(
            radial_gap_mm=float(gap), margin_mm=float(gap-required),
            straight_after_root_mm=float(straight),
            minimum_entry_chamfer_mm=float(max(Decimal(0), root+required-base)) if base >= required else None,
            root_radius_max_mm=float(root), entry_chamfer_min_mm=float(cut),
            scope="parallel_axes_tangent_root_envelope_45deg_entry",
            nominal_model_includes_root=False)
        if pilot := seat.shoulder.pilot:
            play = (_dec(pilot.entry_bore_max_mm)-_dec(neck.diameter_mm)+_dec(req.outer_diameter_loss_mm))/2
            play_margin = _dec(pilot.radial_play_limit_mm)-play
            end = min(_dec(entry.end_mm)-_dec(entry.start_mm), straight+root)
            engagement = max(Decimal(0), end-max(root, _dec(pilot.entry_chamfer_max_mm)))
            if play_margin == 0:
                corner["shoulder_review"]["warnings"] = ["pilot_play_at_limit"]
            if play_margin < 0:
                issues.append("seat_pilot_play")
            if engagement < _dec(pilot.minimum_engagement_mm):
                issues.append("seat_pilot_engagement")
            corner["shoulder_review"].update(max_radial_play_mm=float(play), play_margin_mm=float(play_margin),
                                              min_engagement_mm=float(engagement))
    return dict(entry=seat.stop_face, stop_x_mm=x, paths=paths, issues=issues, **corner,
                support_radii_mm=[float(inner), float(outer)] if width else None,
                support_width_mm=float(width), support_lower_bound_mm2=area,
                scope="fixed_stations_parallel_axes_uninterrupted_flat_annulus",
                production_release=False)


def verify_seat(req, review):
    """Cross-check analytical interference with translated OD sweep solids."""
    from .ir.assembly_resolve import translate
    from .learn.insertion_neighbor import _swept_od
    from .learn.port_body import _cut, _turned
    from .learn.step_pair import _common, _mounted

    seat = req.seat
    lo, hi = seat.min_bore[0].start_mm, seat.min_bore[-1].end_mm
    stock_r = max([seat.flat_outer_min_mm/2, *[b.diameter_mm/2 for b in seat.min_bore]])+1
    stock = _turned((0, 0, 0), (1, 0, 0), [(lo, stock_r), (hi, stock_r)])
    seat_solid = _cut(stock, _swept_od(seat.min_bore, 0))
    profile = [b.model_copy(update={"diameter_mm": b.diameter_mm+seat.outer_diameter_gain_mm})
               for b in req.outer]
    if seat.max_axis_offset_mm >= min(b.diameter_mm for b in seat.min_bore)/2:
        raise ValueError("seat_axis_outside_bore")
    matrix = translate(0, seat.max_axis_offset_mm, 0)[:3]
    if corner := review.get("shoulder_review"):
        # Separate local solid check. The general sweep uses sharp cylindrical
        # bands, so it cannot detect a root striking the entry lip.
        _, _, neck = _shoulder(req.outer, seat)
        entry = seat.min_bore[0 if seat.stop_face == "low_x" else -1]
        r, c = corner["root_radius_max_mm"], corner["entry_chamfer_min_mm"]
        depth = entry.end_mm-entry.start_mm
        a, b = (neck.diameter_mm+seat.outer_diameter_gain_mm)/2, entry.diameter_mm/2
        axis = (1, 0, 0) if seat.stop_face == "low_x" else (-1, 0, 0)
        origin = (review["stop_x_mm"], 0, 0)
        blank = _turned(origin, axis, [(0, stock_r), (depth, stock_r)])
        mouth = _turned(origin, axis, [(0, b+c), (c, b), (depth, b)])
        cone = _turned(origin, axis, [(0, a+r), (r, a)])
        overlap = _common(_cut(blank, mouth), _mounted(cone, matrix))
        if overlap > 1e-7 and corner["margin_mm"] >= 0:
            raise ValueError("seat_root_solid_disagrees_with_gap")
        corner["root_envelope_overlap_mm3"] = overlap
    for side, path in review["paths"].items():
        shift = path["travel_mm"]*(-1 if side == "low_x" else 1)
        envelope = _mounted(_swept_od(profile, shift), matrix)
        overlap = _common(seat_solid, envelope)
        if overlap > 1e-7 and path["path_clear"]:
            raise ValueError("seat_sweep_disagrees_with_gap")
        path["analysis_envelope_overlap_mm3"] = overlap
