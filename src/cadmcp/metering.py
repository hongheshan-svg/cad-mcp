"""Trace flow restrictions and allocate inline control space on two cylinder lines."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .slot_layout import Allowance, Length


class AirDevice(_Input):
    source: Label
    tube_od_mm: Length
    # Relative to the cylinder in the declared reference orientation.
    restriction: Literal["exhaust", "supply", "none", "unknown"]
    inline_length_mm: Length | None = Field(default=None, description="直通件两管口端面间距。缸口件不填")


class AirLine(_Input):
    port: Label
    tube_od_mm: Length
    tube_id_mm: Length | None = None
    inline: Label | None = None
    reversed_inline: bool = False
    before_mm: Length | None = Field(default=None, description="弯头管口至直通件近端面的外露管长")
    after_mm: Length = Field(description="直通件远端或末件出口后保留的直段")
    available_mm: Length | None = Field(default=None, description="从缸口件出口起算的可用直线空间")
    allowance_mm: Allowance

    @model_validator(mode="after")
    def check_line(self):
        if self.tube_id_mm is not None and self.tube_id_mm >= self.tube_od_mm:
            raise ValueError("tube bore must be smaller than OD")
        if (self.inline is None) != (self.before_mm is None) or (self.reversed_inline and not self.inline):
            raise ValueError("only an inline device requires a leading tube and permits reversal")
        return self


class AirRoute(_Input):
    name: Label
    rod: AirLine
    cap: AirLine


class MeteringStudy(_Input):
    basis: Label
    occurrence: Label
    control: Literal["meter_out", "meter_in"]
    bore_mm: Length
    rod_mm: Length
    travel_mm: Length
    devices: dict[Label, AirDevice] = Field(min_length=1, max_length=64)
    routes: list[AirRoute] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_devices(self):
        if self.rod_mm >= self.bore_mm:
            raise ValueError("rod must be smaller than cylinder bore")
        if len({r.name for r in self.routes}) != len(self.routes):
            raise ValueError("duplicate route name")
        for route in self.routes:
            for line in (route.rod, route.cap):
                for name, inline in ((line.port, False), (line.inline, True)):
                    if name is not None and (name not in self.devices or
                                             (self.devices[name].inline_length_mm is not None) != inline):
                        raise ValueError("unknown device or wrong port/inline location")
        return self


def _line(q, line, chamber_ml):
    inline = q.devices[line.inline] if line.inline else None
    length = inline.inline_length_mm if inline else 0.
    required = math.fsum((line.before_mm or 0., length, line.after_mm, line.allowance_mm))
    margin = None if line.available_mm is None else line.available_mm-required
    failures, pending = [], []
    if margin is None:
        pending.append("straight_space")
    elif margin < 0:
        failures.append("straight_space")
    controls = {"exhaust": [], "supply": []}
    for where, name in (("port", line.port), ("inline", line.inline)):
        if name is None:
            continue
        d = q.devices[name]
        if d.tube_od_mm != line.tube_od_mm:
            failures.append(where+"_tube_od")
        flow = d.restriction
        if flow == "unknown":
            pending.append(where+"_direction")
        elif flow != "none":
            if where == "inline" and line.reversed_inline:
                flow = "supply" if flow == "exhaust" else "exhaust"
            controls[flow].append(dict(location=where, device=name))
    tube_ml = None
    if inline:
        if line.tube_id_mm is None:
            pending.append("tube_bore")
        else:
            tube_ml = math.pi*line.tube_id_mm**2*line.before_mm/4000
            if not (tube_ml > 0 and math.isfinite(tube_ml/chamber_ml)):
                raise ValueError("invalid tube volume or ratio")
    return dict(required_mm=required, margin_mm=margin, restrictions=controls, failures=failures,
                pending=pending, swept_ml=chamber_ml, exposed_lead_ml=tube_ml,
                lead_to_swept_ratio=None if tube_ml is None else tube_ml/chamber_ml)


def _motion(lines, supply, exhaust, control):
    paths = {"supply": supply, "exhaust": exhaust}
    metered = "exhaust" if control == "meter_out" else "supply"
    checks = {}
    for flow, side in paths.items():
        line = lines[side]
        actual = line["restrictions"][flow]
        expected = int(flow == metered)
        unknown = any(reason.endswith("_direction") for reason in line["pending"])
        if len(actual) > expected:
            status = "multiple" if expected else "unwanted"
        elif unknown:
            status = "unknown"
        else:
            status = "matched" if len(actual) == expected else "missing"
        checks[flow] = dict(side=side, expected=expected, controls=actual, status=status)
    return checks


def plan_metering(request):
    q = MeteringStudy.model_validate(request)
    factor = math.pi*q.travel_mm/4000
    swept = dict(cap=factor*q.bore_mm**2, rod=factor*(q.bore_mm-q.rod_mm)*(q.bore_mm+q.rod_mm))
    if not all(math.isfinite(v) and v > 0 for v in swept.values()):
        raise ValueError("invalid swept volume")
    rows = []
    for route in q.routes:
        lines = {k: _line(q, getattr(route, k), volume) for k, volume in swept.items()}
        motion = dict(extend=_motion(lines, "cap", "rod", q.control),
                      retract=_motion(lines, "rod", "cap", q.control))
        failed = [f"{k}.{f}" for k, line in lines.items() for f in line["failures"]]
        pending = [f"{k}.{p}" for k, line in lines.items() for p in line["pending"]]
        for direction, paths in motion.items():
            for flow, check in paths.items():
                if check["status"] not in ("matched", "unknown"):
                    failed.append(f"{direction}.{flow}.{check['status']}")
        rows.append(dict(name=route.name, lines=lines, motion=motion, failures=failed, pending=pending,
                         status="rejected" if failed else "incomplete" if pending else "review_only"))
    return dict(status="hold", inputs=q.model_dump(mode="json"), routes=rows,
                pending=["chamber_and_thread_identity", "actual_valve_direction", "insertions_and_bends",
                         "mount_and_access", "flow_pressure_and_transient_response", "loss_of_pressure",
                         "native_motion", "cost_and_bom"],
                purchase_authorized=False, motion_authorized=False, production_release=False)
