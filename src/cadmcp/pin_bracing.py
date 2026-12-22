"""Discrete in-plane stiffness trials for opposed cylindrical side pins."""
from itertools import product
import math
from types import SimpleNamespace

from pydantic import Field, model_validator

from .backed_loads import BackedLoads, _screen
from .ir.common import Strict
from .joint_loads import _cross, _sub, _sum, distribute_loads
from .joint_preload import Positive, Source
from .slot_layout import Allowance, Length


class PinLayout(Strict):
    code: Source
    x_arm_mm: Length | None = Field(None, description="X 向受力销相对螺钉组中心的正负 Y 力臂。留空表示没有该组")
    y_arm_mm: Length | None = Field(None, description="Y 向受力销相对螺钉组中心的正负 X 力臂。留空表示没有该组")

    @model_validator(mode="after")
    def active(self):
        if self.x_arm_mm is None and self.y_arm_mm is None:
            raise ValueError("at least one opposed support group required")
        return self


class PinRatings(Strict):
    basis: Source
    transverse_limit_N: Positive = Field(description="单销横力限值，需涵盖材料、侧壁接触、孔壁和固定方式")
    root_moment_limit_Nmm: Positive = Field(description="按所用伸出量与嵌入条件折算至贴合面的单销许用弯矩")
    minimum_insertion_mm: Length


class PinBracing(Strict):
    template: BackedLoads
    basis: Source
    diameter_mm: Length
    insertion_mm: Length
    projection_mm: Length
    web_min_mm: Length
    side_margin_mm: Length
    gap_mm: Allowance = Field(description="名义侧隙。正间隙不计入滑移前的分担，零间隙只代表理想接触")
    stiffness_ratios: list[Positive] = Field(min_length=1, max_length=6,
        description="单销法向刚度与单螺钉处等效面内切向刚度的比值。逐点试算，不插值")
    ratings: PinRatings | None = None
    layouts: list[PinLayout] = Field(min_length=1, max_length=6)
    export_code: Source | None = Field(None, description="只导出指定试件，需全部给定工况与离散刚度点无冲突")
    pin_part_no: Source
    pin_material: Source

    @model_validator(mode="after")
    def coherent(self):
        t = self.template
        if t.process is None or t.parts or any(s.rotation for s in t.states):
            raise ValueError("use explicit static point loads and preload limits on the fixed machine foot")
        codes = [s.code for s in self.layouts]
        if len(set(c.casefold() for c in codes)) != len(codes) or self.export_code and self.export_code not in codes:
            raise ValueError("duplicate group or unknown export code")
        if self.pin_part_no.casefold() in {name.casefold() for name in
                                         [t.joint.internal.part_no, *(s.external.part_no for s in t.joint.options)]}:
            raise ValueError("provide a distinct pin part number")
        if len(set(self.stiffness_ratios)) != len(self.stiffness_ratios) or max(self.stiffness_ratios) > 1e6:
            raise ValueError("use distinct stiffness samples within supported range")
        if len(self.layouts)*len(self.stiffness_ratios)*len(t.states)*len(t.joint.axes_mm) > 1536:
            raise ValueError("split the support study into smaller batches")
        return self


def pin_sites(layout, center, gap):
    return [dict(side=side+axis, offset_mm=offset+sign*arm, gap_mm=gap)
            for axis, arm, offset in (("X", layout.x_arm_mm, center[1]), ("Y", layout.y_arm_mm, center[0]))
            if arm for sign in (-1, 1) for side in ("-", "+")]


def pin_reactions(distribution, case, layout, sites, diameter, ratio):
    """Symmetric lines cancel translation/rotation cross terms at the fastener centroid.

    Each opposed pair acts as one bilateral spring, delivered by one compressive
    contact only. Small in-plane movement, no tilt coupling or tangential pin grip.
    """
    center = distribution["center_mm"]
    points = distribution["points_mm"]
    polar = math.fsum(math.dist(p[:2], center[:2])**2 for p in points)
    arms = (layout.x_arm_mm or 0., layout.y_arm_mm or 0.)
    turn = case["moment_Nmm"][2]/(polar+2*ratio*math.fsum(a*a for a in arms))
    rows = []
    for index, pin in enumerate(sites):
        side = pin["side"]
        axis = 0 if side[1] == "X" else 1
        sign = 1 if side[0] == "+" else -1
        arm = (pin["offset_mm"]-center[1-axis])*(1 if axis else -1)
        shift = case["force_N"][axis]/(len(points)+2*ratio)
        demand = max(0., sign*ratio*(shift+arm*turn))
        if demand:
            force = [0., 0., 0.]
            force[axis] = sign*demand
            location = list(pin["axis_mm"])
            location[axis] -= sign*diameter/2
            rows.append(dict(site=index, side=side, demand_N=demand, transmitted_N=force, contact_xy_mm=location))
    return rows


def _vertex(q, source, dist, contacts, heights, geometry):
    """Already factored wrench, re-applied at the original centre exactly once."""
    center = dist["center_mm"]
    moments = [_cross(_sub((*row["contact_xy_mm"], center[2]-z), center), row["transmitted_N"])
               for row, z in zip(contacts, heights, strict=True)]
    transferred = _sum([r["transmitted_N"] for r in contacts])
    torque = _sum(moments)
    force = _sub(source["force_N"], transferred)
    moment = _sub(source["moment_Nmm"], torque)
    state = SimpleNamespace(case=source["case"], design_factor=1., couple_Nmm=moment,
                            forces=[SimpleNamespace(at_mm=center, force_N=force)])
    delta, _ = distribute_loads(dist["points_mm"], dist["outward"], [state], [], include_compression=True)
    reactions = delta["cases"][0]["sites"]
    forces = [s["force_N"] for s in reactions]
    torques = [_cross(_sub(p, center), f) for p, f in zip(dist["points_mm"], forces, strict=True)]
    ef = math.dist(_sum([*forces, transferred]), source["force_N"])
    em = math.dist(_sum([*torques, torque]), source["moment_Nmm"])
    if ef > 1e-7*max(1., math.hypot(*source["force_N"])) or em > 1e-7*max(1., math.hypot(*source["moment_Nmm"])):
        raise ValueError("pin and screw force or moment residual too large")
    results = []
    for s, ring, fit in zip(reactions, geometry["support"], geometry["candidate"]["sites"], strict=True):
        window = _screen(q.template.process, dict(s, case=source["case"]), ring,
                         fit["thread"]["minimum_axial_overlap_mm"])
        results.append(dict(site=s["site"], opening_N=s["opening_bound_N"], shear_N=s["shear_N"],
                            reserve_N=window["reserve_N"], slip_margin_N=window["margins_N"]["slip"],
                            failures=window["failures"]))
    return dict(heights_mm=heights, sites=results, force_error_N=ef, moment_error_Nmm=em,
                residual_force_N=force, residual_moment_Nmm=moment,
                reserve_N=min(s["reserve_N"] for s in results))


def check_ratio(q, layout, geometry, proof, ratio):
    dist = geometry["distribution"]
    cases = []
    failed = False
    for source in dist["cases"]:
        contacts = pin_reactions(dist, source, layout, proof["sites"], q.diameter_mm, ratio if not q.gap_mm else 0.)
        # Vary each line's height independently. For fixed in-plane loads the
        # normal reactions are affine in heights. Bound both opening and compression.
        vertices = [_vertex(q, source, dist, contacts, h, geometry)
                    for h in product((0., q.projection_mm), repeat=len(contacts))]
        failures = sorted({reason for v in vertices for s in v["sites"] for reason in s["failures"]})
        for row in contacts:
            row["root_bound_Nmm"] = row["demand_N"]*q.projection_mm
            row["failures"] = []
            if q.ratings:
                if row["demand_N"] > q.ratings.transverse_limit_N:
                    row["failures"].append("pin_transverse")
                if row["root_bound_Nmm"] > q.ratings.root_moment_limit_Nmm:
                    row["failures"].append("pin_root")
        if q.ratings and q.insertion_mm < q.ratings.minimum_insertion_mm:
            failures.append("pin_rating_not_applicable")
        failed |= bool(failures or any(r["failures"] for r in contacts))
        cases.append(dict(case=source["case"], contacts=contacts, height_vertices=len(vertices),
                          worst=min(vertices, key=lambda v: v["reserve_N"]), failures=failures,
                          slip_margin_N=min(s["slip_margin_N"] for v in vertices for s in v["sites"]),
                          max_force_error_N=max(v["force_error_N"] for v in vertices),
                          max_moment_error_Nmm=max(v["moment_error_Nmm"] for v in vertices)))
    return dict(ratio=ratio, cases=cases, reserve_N=min(c["worst"]["reserve_N"] for c in cases),
                peak_pin_N=max((r["demand_N"] for c in cases for r in c["contacts"]), default=0.),
                screening="conflict" if failed else "incomplete" if not q.ratings or q.gap_mm else "trial_only")
