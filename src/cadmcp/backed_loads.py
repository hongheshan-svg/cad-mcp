"""Trial-only load transfer through a registered, backed counterbore group."""
from decimal import Decimal
from types import SimpleNamespace

from pydantic import Field, model_validator

from .backed_fastening import BackedJoint
from .drawing_scope import spec_digest
from .ir.common import Strict
from .joint_loads import CarriedPart, LoadState, carried_frames, distribute_loads, validate_moving_scope
from .joint_preload import Positive, PreloadLimits, Source, preload_window
from .slot_layout import Length


class BackedProcess(PreloadLimits):
    head_pressure_limit_MPa: Positive = Field(description="实际头下允许平均面压，含局部效应折减")
    interface_pressure_limit_MPa: Positive = Field(description="贴合面允许平均面压，含局部效应折减")
    residual_min_N: Positive


class BackedLoads(Strict):
    joint: BackedJoint
    screw_code: Source
    bearing_outer_min_mm: Length = Field(description="扣除倒角和尺寸偏差后的头下最小平面外径")
    bearing_inner_max_mm: Length = Field(description="含圆角与退刀槽的头下最大排除直径")
    basis: Source = Field(description="工作载荷、坐标、承压环和试算假设依据")
    carried_instances: list[Source] = Field(max_length=64, description="传力件实例清单，纯点力试算填空")
    parts: list[CarriedPart] = Field(max_length=64)
    states: list[LoadState] = Field(min_length=1, max_length=64)
    process: BackedProcess | None = None

    @model_validator(mode="after")
    def coherent(self):
        validate_moving_scope(self.parts, self.carried_instances, self.states)
        if not self.parts and any(s.rotation or any(s.gravity_m_s2+s.base_acceleration_m_s2)
                                  for s in self.states):
            raise ValueError("mass loads require measured carried parts")
        if len(self.joint.axes_mm) < 3:
            raise ValueError("at least three non-collinear axes required")
        if self.screw_code not in {o.external.part_no for o in self.joint.options}:
            raise ValueError("unknown screw option")
        if self.joint.export_code not in (None, self.screw_code):
            raise ValueError("export and load trial must identify the same screw")
        return self


def _d(value):
    return Decimal(str(value))


def _screen(process, result, support, overlap):
    # Opening and compression bound different extremes. Never credit compression
    # as extra friction. Evaluate even a fully compressed or unloaded site.
    area = _d(support["area_mm2"])
    opening = result["opening_bound_N"]
    compression = _d(result["compression_bound_N"])
    demand = SimpleNamespace(case=result["case"], opening_N=opening, transverse_N=result["transverse_bound_N"])
    window = preload_window(process, [demand], process.residual_min_N, overlap,
                            extra_limits_N={"head_pressure": area*_d(process.head_pressure_limit_MPa)})
    case, = window.pop("cases")
    peak = _d(process.installed_max_N)+_d(process.gain_max_N)
    cap = area*_d(process.interface_pressure_limit_MPa)-compression-_d(process.gain_max_N)
    margin = cap-_d(process.installed_max_N)
    case["margins_N"]["interface_pressure"] = float(margin)
    window["allowed_max_N"] = min(window["allowed_max_N"], float(cap))
    window["reserve_N"] = min(window["reserve_N"], float(margin))
    failures = window["failures"] + case["failures"]
    if margin < 0:
        failures.append("interface_pressure")
    if window["allowed_max_N"] < window["required_min_N"] and "empty_preload_window" not in failures:
        failures.append("empty_preload_window")
    return dict(window, head_MPa=float((peak+_d(opening))/area),
                interface_MPa=float((peak+compression)/area), margins_N=case["margins_N"],
                remaining_N=case["remaining_N"], peak_N=case["peak_N"],
                failures=failures, feasible=not failures)


def review_backed_loads(request: BackedLoads, load):
    from .learn.backed_fastening import _stack

    members, sites, neighbors = _stack(request.joint, load)
    return _review_group(request, members, sites, neighbors, load)


def _review_group(request, members, sites, neighbors, load):
    from .learn.backed_fastening import _trial
    from .learn.backed_support import measure_support

    q = request.joint
    option = next(o for o in q.options if o.external.part_no == request.screw_code)
    screw, _ = _trial(q, option, sites, members, neighbors, load)
    missing = list(q.unresolved)
    if q.evidence != "registered":
        missing.append("registered_geometry")
    if option.safety != "pass":
        missing.append("screw_safety")
    process = request.process
    if not process:
        missing.append("process_and_limits")
    elif process.retention_status != "supported":
        missing.append("retention")
    report = dict(status="hold", evidence="trial", basis=request.basis,
                  input_sha256=spec_digest(request.model_dump(mode="json")),
                  candidate=screw, missing=missing, support=[], distribution=None, window=None,
                  screening="geometry_blocked", pending=["load_path_and_factors", "mass_and_orientation",
                  "contact_stiffness_and_prying", "pressure_peaks", "fatigue", "hardware_and_tool", "native_recheck"],
                  production_release=False, purchase_authorized=False, assembly_authorized=False,
                  strength_verified=False, native_verified=False, thread_verified=False)
    if screw["issues"] or screw["pending"]:
        return report
    m = screw["measured"]
    if (request.bearing_outer_min_mm > m["head_diameter_mm"]+1e-6
            or request.bearing_inner_max_mm < m["shank_mm"]-1e-6):
        raise ValueError("bearing limits exceed measured screw shoulder")
    support = measure_support(members["clamped"], members["tapped"], sites,
                              request.bearing_outer_min_mm, request.bearing_inner_max_mm, q.radial_loss_mm,
                              bore_growth_mm=q.radial_loss_mm)
    report["support"] = support
    if any(_d(s["width_mm"])+Decimal("1e-9") < _d(q.bearing_min_mm) for s in support):
        missing.append("bearing_width_below_minimum")
        return report
    points = [(*s["axis_mm"], s["seat_z_mm"]+s["grip_mm"]) for s in sites]
    frames = carried_frames(request.parts)
    distribution, _ = distribute_loads(points, (0., 0., -1.), request.states, frames, include_compression=True)
    # A pure compressive case still counts for interface bearing.
    distribution.pop("not_screened")
    distribution.update(parts=frames, points_mm=points)
    report.update(distribution=distribution, screening="incomplete")
    rows = []
    for case in distribution["cases"]:
        if not any(case["force_N"]+case["moment_Nmm"]) and not case["spin_bound_Nmm"]:
            raise ValueError("zero resultant and couple cannot establish a load case")
        for reaction, ring, fit in zip(case["sites"], support, screw["sites"], strict=True):
            reaction.update(case=case["case"], axis_mm=ring["axis_mm"])
            if process:
                overlap = fit["thread"]["minimum_axial_overlap_mm"]
                reaction["window"] = _screen(process, reaction, ring, overlap)
                rows.append(reaction)
    if rows:
        low = max(rows, key=lambda r: r["window"]["required_min_N"])
        high = min(rows, key=lambda r: r["window"]["allowed_max_N"])
        lower, upper = low["window"]["required_min_N"], high["window"]["allowed_max_N"]
        window = dict(required_min_N=lower, allowed_max_N=upper, empty=lower > upper,
                      lower_at=[low["case"], low["site"]], upper_at=[high["case"], high["site"]],
                      installed_N=[process.installed_min_N, process.installed_max_N],
                      reserve_N=min(r["window"]["reserve_N"] for r in rows), basis=process.basis)
        conflict = any(not r["window"]["feasible"] for r in rows)
        report.update(window=window, screening="conflict" if conflict else "trial_only")
    return report
