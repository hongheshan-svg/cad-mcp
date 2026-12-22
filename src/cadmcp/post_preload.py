"""Conservative equal-stiffness screening of a rectangular four-fastener joint."""
import math
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import JointLoad, PreloadProcess, Positive, Source, preload_window
from .slot_layout import Allowance, Length


class EndProcess(PreloadProcess):
    end: Literal["bottom", "top"]
    seat_depth_mm: Allowance = Field(description="此承压和预紧工艺对应的名义沉孔深度，上端平面取零")
    grip_mm: Length = Field(description="工艺适用的名义夹持厚度，须包含当前公差范围的依据")
    process_cost: Allowance = Field(description="每处装配、防松及检验成本")


class PostPreload(Strict):
    basis: Source = Field(description="两端接合面、刚度假设、撬力和允许载荷的依据。仅限全程贴合、单摩擦面")
    evidence: Literal["trial", "documented"]
    residual_min_N: Positive
    opening_factor: float = Field(strict=True, ge=1, le=100, description="举升和制停载荷系数之外的拉开力放大系数")
    processes: list[EndProcess] = Field(min_length=1, max_length=48)

    @model_validator(mode="after")
    def valid(self):
        if len({p.name.strip().casefold() for p in self.processes}) != len(self.processes):
            raise ValueError("use a distinct name for every post tightening process")
        if any((p.seat_depth_mm == 0) != (p.end == "top") for p in self.processes):
            raise ValueError("only the top post joint has a plain seat")
        return self


def joint_envelopes(bridge, layout, cycle, gravity):
    """Take moments about each interface centre in the slide-top frame.

    Simultaneously bound lift and acceleration/braking, keep drag and take
    no favourable cancellation, including no credit for direct compression.
    """
    req = bridge.post_screws.preload
    load = bridge.moments
    dx, dy = bridge.post_pitch_mm, bridge.post_row_pitch_mm
    if not dy:
        return dict(issues=["post_single_row_moment"], production_release=False)
    fy = max(cycle.acceleration_mm_s2, cycle.stop_acceleration_mm_s2)*load.factor/1000
    fz = (gravity+load.lift_acceleration_mm_s2/1000)*load.factor
    drag = load.drag_n*load.factor
    groups = {}
    for end in ("bottom", "top"):
        z = layout["shoe_size_mm"][2]+(layout["post_size_mm"][2] if end == "top" else 0.)
        origin = [0., layout["post_y_mm"]-layout["slide_offset_y_mm"], z]
        names = {"attachments", "work", "tray", "arm"}
        if end == "bottom":
            names.add("post")
        cases = []
        for state in layout["moments"]["stations"]:
            parts = [v for v in state["parts"] if v["name"] in names]
            if len(parts) != len(names) or {v["name"] for v in parts} != names:
                raise ValueError("incomplete post load path")
            first = [0., 0., 0.]
            for part in parts:
                coords = [part["center_mm"]] if part["center_mm"] is not None else part["bounds_mm"]
                for i, ref in enumerate(origin):
                    arm = max(abs(v[i]-ref) for v in coords)+load.error_mm
                    first[i] += part["upper_kg"]*arm
            mass = math.fsum(v["upper_kg"] for v in parts)
            x, y, height = first
            mx = fz*y+fy*height+drag*(abs(load.drag_at_mm[2]-z)+load.error_mm)
            my = fz*x
            mz = fy*x+drag*(abs(load.drag_at_mm[0])+load.error_mm)
            vertical, lateral = mass*fz, mass*fy+drag
            # For sites at (±dx/2, ±dy/2), sum(y²)=dy², sum(x²)=dx².
            opening = req.opening_factor*(vertical/4+mx/(2*dy)+my/(2*dx))
            shear = lateral/4+mz/(2*math.hypot(dx, dy))
            cases.append(dict(station=state["station"], product=state["product"], upper_kg=mass,
                              bound_N=[0., lateral, vertical], bound_Nmm=[mx, my, mz],
                              opening_N=opening, transverse_N=shear))
        if not cases:
            raise ValueError("no station loads for post joint")
        groups[end] = dict(origin_mm=origin, parts=sorted(names), cases=cases)
    return dict(issues=[], groups=groups, evidence=req.evidence, strength_verified=False,
                contact_verified=False, production_release=False)


def qualify_group(req, envelope, group, end, depth):
    loads = [JointLoad(case=f"{end}-{v['station']}", opening_N=v["opening_N"],
                       transverse_N=v["transverse_N"]) for v in envelope["groups"][end]["cases"]]
    for row in group["options"]:
        if row["issues"]:
            continue
        windows = []
        for proc in req.processes:
            if (proc.end != end or proc.screw_code != row["code"]
                    or abs(proc.grip_mm-group["grip_mm"]) > 1e-8 or proc.seat_depth_mm != depth):
                continue
            check = preload_window(proc, loads, req.residual_min_N, row["overlap_mm"])
            check["process_cost"] = proc.process_cost
            if proc.retention_status != "supported" and req.evidence == "documented":
                check["failures"].append("retention_unconfirmed")
                check["feasible"] = False
            windows.append(check)
        row["preload_checks"] = windows
        valid = [v for v in windows if v["feasible"]]
        if valid:
            # Only within the same hardware geometry and loading envelope.
            best = min(valid, key=lambda v: (Decimal(str(v["process_cost"])), -v["reserve_N"]))
            row["process"] = dict(name=best["name"], process_cost=best["process_cost"],
                                  reserve_N=best["reserve_N"], retention_status=best["retention_status"])
        else:
            row["issues"].append("post_preload_failed" if windows else "post_process_missing")
