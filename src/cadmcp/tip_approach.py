"""First contact of a coaxial solid tip entering a piecewise linear through bore."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .handle_sweep import CoaxialProfile
from .ir.common import Strict
from .tip_fit import TipFitStudy, _first, fit_study

Distance = Annotated[float, Field(ge=0, le=1e6)]


class TipApproach(Strict):
    entry: Literal["low_x", "high_x"]
    initial_gap_mm: Distance
    free_slide_mm: Distance | None = None
    tip: CoaxialProfile
    fit_study: TipFitStudy | None = None
    relative_travel_mm: list[Distance] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def check_tip(self):
        bands = self.tip.bands
        if bands[0].x_min_mm != 0 or any(
                a.radius_at_max_mm == 0 or b.radius_at_min_mm == 0 for a, b in zip(bands, bands[1:])):
            raise ValueError("tip_requires_connected_profile_from_zero")
        if any(x-self.initial_gap_mm > bands[-1].x_max_mm+1e-9 for x in self.relative_travel_mm):
            raise ValueError("tip_travel_beyond_profile")
        return self


def review_tip(req, profiles, insert):
    from .learn.port_body import _turned
    from .learn.step_pair import _common, _mounted, _require_solid
    from .ir.assembly_resolve import translate

    high = req.entry == "high_x"
    direction = -1 if high else 1
    points = profiles["bore"][::-1] if high else profiles["bore"]
    mouth = points[0][0]
    bore = [(direction*(x-mouth), r) for x, r in points]
    bands = req.tip.bands
    study = fit_study(req, bore) if req.fit_study else None
    hit = _first(bands, bore)
    contact = None
    travels = set(req.relative_travel_mm)
    if hit:
        depth, s, t, i, j, radius = hit
        advance = depth+req.initial_gap_mm
        contact = dict(penetration_mm=depth, relative_travel_mm=advance, behind_tip_mm=s,
                       bore_depth_mm=t, local_x_mm=mouth+direction*t, radius_mm=radius,
                       tip_band_index=i, bore_band_from_entry=j)
        if req.free_slide_mm is not None:
            contact["ideal_travel_after_free_slide_mm"] = advance+req.free_slide_mm
        travels.add(advance)
    stations = []
    for b in bands:
        stations.extend([(b.x_min_mm, b.radius_at_min_mm), (b.x_max_mm, b.radius_at_max_mm)])
    tip = _require_solid(_turned((mouth, 0, 0), (-direction, 0, 0), stations))
    samples = []
    for travel in sorted(travels):
        p = travel-req.initial_gap_mm
        moved = _mounted(tip, translate(direction*p, 0, 0)[:3])
        volume = _common(insert, moved)
        if volume > 1e-7 and (not hit or p <= hit[0]+1e-9):
            raise ValueError("tip_contact_inconsistent_with_solid")
        samples.append(dict(relative_travel_mm=travel, penetration_mm=p, rigid_overlap_mm3=volume))
    return dict(entry=req.entry, initial_gap_mm=req.initial_gap_mm, first_contact=contact,
                fit_study=study,
                covered_penetration_mm=bands[-1].x_max_mm, samples=samples,
                scope="nominal_coaxial_rigid_tip_free_state_bore", compression_verified=False,
                production_release=False)
