"""Co-moving turned neighbour against the mounted fitting's swept box."""
import math
from fractions import Fraction
from typing import Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .port_body import Position
from .port_tip import TipSegment, _minimum, _q


class FittingShaft(Strict):
    obstacle: Source
    basis: Source
    coverage: Literal["trial", "enclosing"] = "trial"
    x_start_mm: Position
    axis_y_mm: Position
    axis_z_mm: Position
    segments: list[TipSegment] = Field(min_length=1, max_length=64,
        description="沿零位局部 +X 连续排列的轴类外包络，包含位置偏差")

    @model_validator(mode="after")
    def check(self):
        if any(not max(s.start_radius_mm, s.end_radius_mm) for s in self.segments):
            raise ValueError("empty shaft segment")
        return self


def shaft_clearance(shaft, box, fitting, threshold):
    # Both parts translate by the same X displacement. Project the full
    # seat tolerance box onto the shaft's radial plane, rounding inward.
    y, z = _q(shaft.axis_y_mm), _q(shaft.axis_z_mm)
    radial2 = sum(max(0, fitting[i]-center, center-fitting[i+1])**2
                  for i, center in ((2, y), (4, z)))
    scale = 10**12
    radial = Fraction(math.isqrt(int(radial2*scale**2)), scale)
    start = _q(shaft.x_start_mm)
    # CAD transforms can return 9.950000000000001 for a nominal 9.95.
    # Cover round-off by enlarging the fitting box, never by increasing the gap.
    end = start+sum(_q(s.length_mm) for s in shaft.segments)
    axial_slack = max(0, start-box[0], box[1]-end)
    extent = max(abs(box[i]-c) for i, c in ((2, y), (3, y), (4, z), (5, z)))
    maximum = max(_q(max(s.start_radius_mm, s.end_radius_mm)) for s in shaft.segments)
    radial_slack = max(0, extent-maximum)
    if max(axial_slack, radial_slack) > Fraction(1, 10**10):
        raise ValueError("shaft profile does not cover neighbour bounds")
    radial = max(Fraction(0), radial-radial_slack)
    minima = []
    for index, segment in enumerate(shaft.segments):
        r, s = _q(segment.start_radius_mm), _q(segment.end_radius_mm)
        length = _q(segment.length_mm)
        # The common solver uses depth = -u. Reflect the box's X limits.
        gap2, x = _minimum(start, start+length, r, (s-r)/length,
                           -fitting[1]-axial_slack, -fitting[0]+axial_slack,
                           radial, Fraction(0), Fraction(0))
        minima.append((gap2, index, x))
        start += length
    gap2, index, x = min(minima)
    return dict(obstacle=shaft.obstacle, coverage=shaft.coverage, segment_index=index,
                closest_x_mm=float(x), gap_lower_bound_mm=math.sqrt(gap2),
                exceeds_clearance=gap2 > threshold,
                passed=shaft.coverage == "enclosing" and gap2 > threshold, production_release=False)


class ShaftStep(Strict):
    file: Source
    expected_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    origin: Literal["reference", "reconstruction"]
    basis: Source
    offset_mm: tuple[Position, Position, Position]
    rotate_deg: tuple[Position, Position, Position]
