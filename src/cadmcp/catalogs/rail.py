"""Compare a cut rail with a supplied catalogue and a blind-tapped support."""
from fractions import Fraction
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..blind_screw import blind_screw
from ..ir import PartSpec
from ..ir.resolve import resolve_part
from ..pneumatic_screen import Source

_Positive = Annotated[float, Field(gt=0, le=1e8)]


class RailCatalog(BaseModel):
    """Single top-mounted rail. Hole centres fixed, cut deviations independent."""
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    model: Source
    source: Source
    pitch_mm: _Positive
    min_length_mm: _Positive
    max_length_mm: _Positive
    min_end_mm: _Positive
    max_end_mm: _Positive
    end_lower_mm: float = Field(ge=-1e8, le=0)
    end_upper_mm: float = Field(ge=0, le=1e8)
    height_mm: _Positive
    recess_depth_mm: _Positive
    screw_nominal_mm: _Positive
    screw_length_mm: _Positive

    @model_validator(mode="after")
    def limits(self):
        if not self.model.strip() or not self.source.strip():
            raise ValueError("rail model and source required")
        if (self.min_end_mm > self.max_end_mm or self.min_length_mm > self.max_length_mm
                or self.recess_depth_mm >= self.height_mm):
            raise ValueError("invalid rail catalogue bounds or mounting shoulder")
        return self


def _mm(v):
    return Fraction(str(v))


def compare_rail(catalog, hardware):
    length = _mm(hardware.rail_length_mm)
    holes = list(map(_mm, hardware.hole_offsets_mm))
    pitch = _mm(catalog.pitch_mm)
    if any(b-a != pitch for a, b in zip(holes, holes[1:])):
        raise ValueError("rail holes deviate from catalogue pitch")
    ends = [holes[0], length-holes[-1]]
    intervals = [(e+_mm(catalog.end_lower_mm), e+_mm(catalog.end_upper_mm)) for e in ends]
    if not _mm(catalog.min_length_mm) <= length <= _mm(catalog.max_length_mm):
        raise ValueError("nominal rail length outside catalogue")
    if any(lo < _mm(catalog.min_end_mm) or hi > min(pitch/2, _mm(catalog.max_end_mm))
           for lo, hi in intervals):
        raise ValueError("cut end range outside catalogue or half pitch")
    return dict(model=catalog.model, source=catalog.source, hole_count=len(holes),
                end_distances_mm=list(map(float, ends)),
                end_intervals_mm=[list(map(float, pair)) for pair in intervals],
                mounting_screw=None, procurement_verified=False, production_release=False)


def check_rail_screw(catalog, trial_part, rail_feature, mount=None, layout=None):
    part = resolve_part(PartSpec.model_validate(trial_part))
    taps = [h for h in part.holes if h.name == rail_feature]
    if (len(taps) != 1 or taps[0].type != "tapped" or taps[0].through
            or taps[0].nominal != catalog.screw_nominal_mm):
        raise ValueError("catalogue screw requires matching blind rail taps")
    h = taps[0]
    grip = _mm(catalog.height_mm)-_mm(catalog.recess_depth_mm)
    screw = blind_screw(dict(length_mm=catalog.screw_length_mm, grip_mm=float(grip),
                             thread_depth_mm=h.thread_depth, pilot_depth_mm=h.depth))
    result = dict(grip_mm=float(grip), thread_depth_mm=h.thread_depth, pilot_depth_mm=h.depth,
                  mounting_screw=screw)
    if mount:
        result["mount"] = mount.screen(h, float(grip), catalog.recess_depth_mm, layout)
    return result
