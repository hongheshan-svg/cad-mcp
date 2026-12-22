"""Rigid translating two-block screen. Z follows the drive, distances are in mm."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_pickup import Pose
from .learn.tripod import Coordinate
from .row_moment import Capacity, Point
from .stepped_joint import _rigid_matrix


class NativeUnit(Strict):
    native: str = Field(min_length=1, max_length=2048)
    native_sha256: Digest
    configuration: Label


class InstalledMass(Strict):
    instance: Label
    backing_from_part_mm: Pose
    basis: Label

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.backing_from_part_mm)
        return self


class MovingPart(InstalledMass):
    source: RouteExport
    mass_kg: Capacity
    density_kg_m3: Capacity


class UnitMass(InstalledMass):
    unit_mass_range_kg: tuple[Capacity, Capacity] = Field(description="每件总质量试算上下界")

    @model_validator(mode="after")
    def ordered(self):
        if self.unit_mass_range_kg[0] > self.unit_mass_range_kg[1]:
            raise ValueError("reversed accessory unit mass range")
        return self


class MovingAccessory(UnitMass):
    """Rigid purchased part. The mass belongs to the unit, not to each solid."""
    source: RouteExport
    body_count: int = Field(ge=1, le=32, strict=True)


class BoundedAccessory(UnitMass):
    """Hypothetical local centroid bounds, not an attestation of native geometry."""
    source: NativeUnit
    center_box_mm: tuple[Point, Point] = Field(description="原件局部坐标系内质心位置的试算下角、上角，须给出依据")

    @model_validator(mode="after")
    def ordered_box(self):
        if any(lo > hi for lo, hi in zip(*self.center_box_mm, strict=True)):
            raise ValueError("reversed accessory center bounds")
        return self


class LoadPoint(Strict):
    mass_kg: Capacity
    center_mm: Point = Field(description="相对原双滑块中点在轨底投影的 XYZ，沿驱动坐标系")


class TwinCase(Strict):
    acceleration_z_m_s2: Coordinate = Field(description="沿伸出方向为正的有符号加速度")
    payload: dict[Label, LoadPoint] = Field(default_factory=dict, max_length=16)
    force_n: Point = (0., 0., 0.)
    application_mm: Point = (0., 0., 0.)
    couple_nm: Point = (0., 0., 0.)


class LoadLimits(Strict):
    basis: Label = Field(description="项目折减后分量筛查限值依据，不能直接填样本动额定载荷")
    block_x_n: Capacity
    block_y_n: Capacity
    pair_roll_nm: Capacity
    drive_n: Capacity


class RailMass(Strict):
    basis: Label
    block_kg: Capacity
    center_height_mm: Capacity = Field(description="每只滑块质心到轨底的假设高度")
    reaction_height_mm: Capacity = Field(description="横向与法向反力作用平面到轨底的假设高度")
    limits: LoadLimits | None = None


class TwinLoads(Strict):
    basis: Label
    omitted: list[Label] = Field(max_length=64, description="未计入的随动件和工况，空表也不能证明完整")
    gravity_m_s2: Point
    members: list[MovingPart] = Field(min_length=2, max_length=64,
                                       description="包含移动基板及叉件，不重复登记滑块、转接板或垫片")
    accessories: list[MovingAccessory | BoundedAccessory] = Field(
        default_factory=list, max_length=64, description="以当前姿态整体随动的外购件，每个实装位置单列")
    original: RailMass
    replacement: RailMass
    cases: dict[Label, TwinCase] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def check(self):
        moving = self.members + self.accessories
        names = {m.instance.casefold() for m in moving}
        if len(names) != len(moving):
            raise ValueError("moving instance counted twice")
        if sum(a.body_count for a in self.accessories if isinstance(a, MovingAccessory)) > 128:
            raise ValueError("too many moving accessory solids")
        for case in self.cases.values():
            points = {name.casefold() for name in case.payload}
            if len(points) != len(case.payload) or names & points:
                raise ValueError("duplicate payload or moving instance")
        return self


def _terms(point, force, couple, line, height, pitch):
    """Signed loads transmitted to the rail at -pitch/2 and +pitch/2.

    Balance axial force with a drive parallel to Z. Include the moment of
    that reaction before splitting the two transverse components. A single
    centreline cannot resolve roll into a transverse force couple.
    """
    x, y, z = point
    fx, fy, fz = force
    u, v = line
    mx = (y-v)*fz-z*fy+1000*couple[0]
    my = z*fx+(u-x)*fz+1000*couple[1]
    mz = x*fy-(y-height)*fx+1000*couple[2]
    return (fx/2-my/pitch, fy/2+mx/pitch, fx/2+my/pitch, fy/2-mx/pitch,
            mz/1000, -fz, mx/1000, my/1000, fx, fy)


def _interval(rows):
    """Independent units. All extremes for one unit share its total mass."""
    return [math.fsum(f(options) for options in rows) for f in (min, max)]


def _zero_crossings(labels, rest, end, acceleration):
    """Bracket first and last zeros on a ramp from zero acceleration.

    Each possible mass assignment gives one affine line. If all lines start
    on one side, the sets that have reached zero can only grow along the ramp.
    Interpolate individual contributions before taking interval extremes.
    """
    events = {}
    if not acceleration:
        return events
    for i, label in enumerate(labels[:4]):
        before = _interval([row[i] for row in rest])
        if before[0] <= 0 <= before[1]:
            continue
        sign = 1. if before[0] > 0 else -1.
        bounds = []
        for mode in (min, max):
            def reached(fraction):
                return math.fsum(mode(sign*(a+(b-a)*fraction)
                                      for a, b in zip(r[i], s[i], strict=True))
                                 for r, s in zip(rest, end, strict=True)) <= 0.

            if not reached(1.):
                bounds.append(None)
                continue
            lo, hi = 0., 1.
            for _ in range(48):
                mid = (lo+hi)/2
                if reached(mid):
                    hi = mid
                else:
                    lo = mid
            bounds.append(hi*acceleration)
        if bounds[0] is not None:
            events[label] = dict(initial_n=before, first_zero_m_s2=bounds[0], all_reach_zero_m_s2=bounds[1])
    return events


def _bidirectional(terms, start):
    """Max |X|+|Y| with a shared mass and centroid for each body across both axes."""
    def peak(sx, sy):
        return math.fsum(max(sx*x+sy*y for x, y in zip(row[start], row[start+1], strict=True))
                         for row in terms)
    return max(peak(sx, sy) for sx in (-1, 1) for sy in (-1, 1))


def _case(pitch, line, gravity, model, case, bodies, *, bidirectional=False, relative=None):
    rest, terms = [], []

    def add(centers, force, couple, kg, *, mass=False):
        # A unit centroid is a convex combination of solid centroids. At a
        # fixed acceleration the extrema occur at one solid and one mass
        # endpoint. Keep the same vertex order along the acceleration ramp.
        def options(vector):
            values = [_terms(c, vector, couple, line, model.reaction_height_mm, pitch) for c in centers]
            return [tuple(a*m for a in column for m in kg) for column in zip(*values, strict=True)]

        terms.append(options(force))
        rest.append((options(gravity) if mass else terms[-1])[:4])

    add([case.application_mm], case.force_n, case.couple_nm, (1.,))
    inertia = (*gravity[:2], gravity[2]-case.acceleration_z_m_s2)
    coupled = False

    def add_mass(name, centers, kg):
        nonlocal coupled
        force = inertia
        if relative and name in relative:
            offset, acceleration = relative[name]
            centers = [tuple(a+b for a, b in zip(c, offset, strict=True)) for c in centers]
            force = tuple(a-b for a, b in zip(inertia, acceleration, strict=True))
            coupled |= any(acceleration)
        add(centers, force, (0., 0., 0.), kg, mass=True)

    for item in bodies:
        centers = item["center_vertices_mm"] if "center_vertices_mm" in item else [item["center_mm"]]
        add_mass(item.get("instance"), centers, item["mass_range_kg"])
    for name, point in case.payload.items():
        add_mass(name, [point.center_mm], (point.mass_kg,))
    labels = ("minus_x_n", "minus_y_n", "plus_x_n", "plus_y_n", "pair_roll_nm", "drive_n",
              "moment_x_nm", "moment_y_nm", "total_x_n", "total_y_n")
    values = {key: _interval(column) for key, column in zip(labels, zip(*terms), strict=True)}
    peaks = {key: max(map(abs, v)) for key, v in values.items()}
    peaks = dict(block_x_n=max(peaks["minus_x_n"], peaks["plus_x_n"]),
                 block_y_n=max(peaks["minus_y_n"], peaks["plus_y_n"]),
                 pair_roll_nm=peaks["pair_roll_nm"], drive_n=peaks["drive_n"])
    margins = None if model.limits is None else {k: getattr(model.limits, k)-v for k, v in peaks.items()}
    initial = {label: _interval([row[i] for row in rest]) for i, label in enumerate(labels[:4])}
    # Widths add exactly for independent units. Rank the part of the
    # uncertainty one could remove by measuring a particular unit.
    sources = {}
    for i, label in enumerate(labels[:6]):
        widths = []
        for body, row in zip(bodies, terms[1:1+len(bodies)], strict=True):
            width = max(row[i])-min(row[i])
            if width > 0:
                widths.append(dict(instance=body.get("instance"), width=width))
        if widths:
            sources[label] = sorted(widths, key=lambda w: -w["width"])
    combined = {}
    if bidirectional:
        combined["bidirectional_n"] = dict(minus=_bidirectional(terms, 0), plus=_bidirectional(terms, 2))
    return dict(**combined, acceleration_z_m_s2=case.acceleration_z_m_s2,
                payload_kg=sum(p.mass_kg for p in case.payload.values()),
                initial_zero_possible=[key for key, (lo, hi) in initial.items() if lo <= 0 <= hi],
                uncertainty_sources=sources,
                ranges=values, required=peaks, component_margins=margins,
                # With a second acceleration there is no unique ramp in primary-axis units.
                zero_crossings={} if coupled else _zero_crossings(labels, rest, terms, case.acceleration_z_m_s2),
                **({"zero_crossings_omitted": "independent_accelerations"} if coupled else {}))


def evaluate_loads(loads, model, pitch, line, common, extra=(), *, bidirectional=False, relative=None):
    if not math.isfinite(pitch) or pitch <= 1e-5:
        raise ValueError("positive block spacing required")
    bodies = [*common, *extra]
    for side in (-1, 1):
        bodies.append(dict(center_mm=[0., model.center_height_mm, side*pitch/2],
                           mass_range_kg=[model.block_kg]*2))
    cases = {name: _case(pitch, line, loads.gravity_m_s2, model, case, bodies, bidirectional=bidirectional,
                         relative=relative.get(name) if relative else None)
             for name, case in loads.cases.items()}
    peaks = {}
    for k in next(iter(cases.values()))["required"]:
        name = max(cases, key=lambda n: cases[n]["required"][k])
        peaks[k] = dict(case=name, value=cases[name]["required"][k])
    exceeded = [k for k, row in peaks.items() if model.limits and row["value"] > getattr(model.limits, k)]
    return dict(pitch_mm=pitch, model=model.model_dump(mode="json"), cases=cases, peaks=peaks,
                moving_without_payload_kg=_interval([b["mass_range_kg"] for b in bodies]),
                component_limits_exceeded=exceeded, limits_provided=model.limits is not None,
                load_verified=False, motion_authorized=False, production_release=False)
