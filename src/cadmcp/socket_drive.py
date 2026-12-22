"""Straight hex insertion into measured sockets, before torque is applied."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile
from .selection_order import screening_only
from .slot_layout import Allowance, Length


class DriveTolerance(Strict):
    tool_flats_pm_mm: Allowance
    socket_flats_pm_mm: Allowance
    clock_error_deg: float = Field(strict=True, ge=0, le=30, description="相对最近一组平行对边的最大绕轴转角")


class HexProbe(Strict):
    flats_mm: Length
    insertion_mm: Length
    minimum_straight_mm: Length
    radial_loss_mm: Allowance
    max_side_gap_mm: Length
    tolerance: DriveTolerance | None = None

    @property
    def largest_flats_mm(self):
        return self.flats_mm + (self.tolerance.tool_flats_pm_mm if self.tolerance else 0.)

    @model_validator(mode="after")
    def valid_tool(self):
        if self.tolerance and self.tolerance.tool_flats_pm_mm >= self.flats_mm:
            raise ValueError("tool tolerance consumes the across-flats dimension")
        return self


class DriveSample(Strict):
    code: Label
    source: RingFile


class SocketStudy(Strict):
    basis: Label
    samples: list[DriveSample] = Field(min_length=1, max_length=16)
    key: HexProbe
    inspect_code: Label | None = Field(None, description="指定样件时回读螺钉和偏转量规的双实体 STEP")

    @model_validator(mode="after")
    def identities(self):
        if self.key.tolerance is None:
            raise ValueError("give explicit drive tolerances, even for a nominal trial")
        if len({s.code.strip().casefold() for s in self.samples}) != len(self.samples):
            raise ValueError("duplicate socket code")
        if len({s.source.sha256.lower() for s in self.samples}) != len(self.samples):
            raise ValueError("duplicate socket source")
        if self.inspect_code and not any(s.code == self.inspect_code for s in self.samples):
            raise ValueError("unknown socket code")
        return self


def _contact_angle(available, width):
    """First flat contact for a sharp corner. None means clear throughout 0..30 degrees."""
    if available <= width/2:
        return 0.
    ratio = available*math.sqrt(3)/width
    if ratio > 1:
        return None
    return max(0., 30.-math.degrees(math.acos(ratio)))


def drive_window(key, measured):
    """Extremal support of a rotating regular hexagon along any socket flat normal."""
    tol = key.tolerance
    socket = measured["socket_flats_mm"]
    if tol.socket_flats_pm_mm >= socket:
        raise ValueError("socket tolerance consumes the across-flats dimension")
    # A corner starts 30 degrees from the flat normal. Support grows monotonically
    # towards the normal, while maximum looseness occurs when the flats align.
    angle = math.radians(tol.clock_error_deg)
    support = .5 if not angle else math.cos(math.pi/6-angle)/math.sqrt(3)
    loss = key.radial_loss_mm+measured["trim_error_mm"]
    narrow = (socket-tol.socket_flats_pm_mm)/2-loss
    wide = (socket+tol.socket_flats_pm_mm)/2+loss
    lower = max(math.nextafter(tol.tool_flats_pm_mm, math.inf),
                2*(wide-key.max_side_gap_mm)+tol.tool_flats_pm_mm)
    upper = narrow/support-tol.tool_flats_pm_mm
    return dict(lower_mm=lower, upper_exclusive_mm=upper, nonempty=lower < upper,
                radial_margin_mm=narrow-key.largest_flats_mm*support,
                side_gap_max_mm=wide-(key.flats_mm-tol.tool_flats_pm_mm)/2,
                contact_angle_deg=_contact_angle(narrow, key.largest_flats_mm),
                model_contact_angle_deg=_contact_angle(socket/2-key.radial_loss_mm, key.largest_flats_mm),
                clock_error_deg=tol.clock_error_deg, scope="width_only_parallel_axes")


@screening_only
def study_socket_drive(q, load):
    from .learn.flange_fastening import read_sample, socket_check, export_drive

    results = []
    windows = []
    report = dict(basis=q.basis, status="hold", results=results, issues=[], common_width=None,
                  torque_verified=False, actual_tool_verified=False, installation_verified=False)
    for sample in q.samples:
        raw = load(sample.source)
        try:
            body, measured = read_sample(raw)
        except ValueError as exc:
            results.append(dict(code=sample.code, issues=["unverified_shape"], detail=str(exc)))
            report["issues"].append("unverified_shape")
            continue
        check = socket_check(q.key, body, measured)
        results.append(dict(code=sample.code, measured=measured, **check))
        windows.append(check["window"])
        if check["issues"]:
            report["issues"].append("probe_rejected")
        if sample.code == q.inspect_code:
            report["diagnostic"] = export_drive(q.key, body, measured, sample.code, check)
    if len(windows) == len(q.samples):
        lo = max(w["lower_mm"] for w in windows)
        hi = min(w["upper_exclusive_mm"] for w in windows)
        contact = min((w["contact_angle_deg"] for w in windows if w["contact_angle_deg"] is not None),
                      default=None)
        report["common_width"] = dict(lower_mm=lo, upper_exclusive_mm=hi, nonempty=lo < hi,
                                      first_contact_deg_for_input_key=contact,
                                      scope="width_only_parallel_axes")
        if lo >= hi:
            report["issues"].append("no_common_width")
    report["issues"] = list(dict.fromkeys(report["issues"]))
    return report
