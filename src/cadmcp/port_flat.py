"""Discrete radial flat relocation. All hole depths stay relative to their entry."""
import math
from decimal import Decimal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .port_body import PortBody, Size
from .port_installation import PortInstallation, screen_installation


class PortFlatSearch(Strict):
    basis: Source
    port: Source
    radii_mm: list[Size] = Field(min_length=1, max_length=24, description="允许的轴线至平面距离")
    error_mm: float = Field(strict=True, ge=0, le=10000)
    seat_diameter_mm: Size = Field(description="要求容纳的同心圆形座面外径，包括安装预留")

    installation: PortInstallation | None = None
    stock_diameters_mm: list[Size] | None = Field(
        None, min_length=1, max_length=24, description="允许试算的车削外径清单，省略时锁定原外径")

    @model_validator(mode="after")
    def check(self):
        if len(set(self.radii_mm)) != len(self.radii_mm):
            raise ValueError("repeated flat setting")
        if self.stock_diameters_mm:
            if len(set(self.stock_diameters_mm)) != len(self.stock_diameters_mm):
                raise ValueError("repeated stock diameter")
            if len(self.stock_diameters_mm)*len(self.radii_mm) > 48:
                raise ValueError("at most 48 diameter and radius combinations")
        return self


def search_flat(req, search, evaluate):
    port = next((p for p in req.ports if p.name == search.port), None)
    if not port or port.x_mm is None:
        raise ValueError("flat search requires a radial entry")
    index, flat = next((i, f) for i, f in enumerate(req.flats)
                       if f.side == port.side and f.start_mm < port.x_mm < f.end_mm)
    if any(p.name != port.name and p.side == port.side and flat.start_mm < p.x_mm < flat.end_mm
           for p in req.ports):
        raise ValueError("shared entry flat requires joint seat constraints")
    if search.installation:
        box = search.installation.fitting_box_mm
        entry = req.port_profile(port)[0]
        if any(not box[2*i] <= x <= box[2*i+1] for i, x in enumerate(entry)):
            raise ValueError("original port entry must lie in the fitting box in the zero frame")
    envelope = port.tap.major_max_mm if port.tap else port.bands[0].diameter_mm
    if search.seat_diameter_mm <= envelope:
        raise ValueError("seat diameter must exceed the opening envelope")

    def candidate(diameter, radius):
        raw = req.model_dump()
        raw["diameter_mm"] = diameter
        raw["flats"][index]["radius_mm"] = radius
        return PortBody.model_validate(raw)

    def sample(diameter, value):
        radius = float(value)
        row = dict(radius_mm=radius, passed=False)
        if not .001 <= radius < diameter/2:
            return dict(**row, issues=["flat_outside_stock"])
        half_chord = math.sqrt((diameter/2)**2-radius**2)
        seat = 2*min(half_chord, port.x_mm-flat.start_mm, flat.end_mm-port.x_mm)
        row["available_seat_mm"] = seat
        row["seat_edge_margin_mm"] = (seat-search.seat_diameter_mm)/2
        if seat < search.seat_diameter_mm+1e-6:
            return dict(**row, issues=["seat_space"])
        try:
            trial = candidate(diameter, radius)
        except ValueError:
            return dict(**row, issues=["incompatible_blank"])
        try:
            result, _ = evaluate(trial)
        except ValueError as exc:
            return dict(**row, issues=["geometry_review"], reason=str(exc))
        row.update(passed=not result["issues"], issues=result["issues"])
        tap = result.get("tap_review") or {}
        row["tap_reasons"] = {k: v["reasons"] for k, v in tap.get("taps", {}).items() if v["reasons"]}
        checks = result["pairs"]+tap.get("isolation", [])
        row["pair_issues"] = [p["status"] for p in checks if p["status"] not in ("isolated", "connected")]
        row["minimum_web_margin_mm"] = min((p["gap_mm"]-p["minimum_web_mm"] for p in checks
                                            if p["intent"] == "isolate" and p["gap_mm"] is not None),
                                           default=None)
        return row

    nominal = Decimal(str(flat.radius_mm))
    error = Decimal(str(search.error_mm))
    rows, cache = [], {}
    original = Decimal(str(req.diameter_mm))
    diameters = search.stock_diameters_mm or [req.diameter_mm]
    options = sorted(diameters, key=lambda d: (abs(Decimal(str(d))-original), d))
    settings = sorted((Decimal(str(x)) for x in search.radii_mm), key=lambda x: (abs(x-nominal), x))
    chosen = None
    for diameter in options:
        for value in settings:
            samples = []
            for actual in sorted({value-error, value, value+error}):
                key = diameter, actual
                if key not in cache:
                    cache[key] = sample(diameter, actual)
                samples.append(cache[key])
            passed = all(row["passed"] for row in samples)
            installation = None
            if search.installation:
                installation = screen_installation(search.installation, req.length_mm, diameter,
                                                   port.side, nominal, value, error, ports=req.ports)
                passed = passed and installation["passed"]
            rows.append(dict(diameter_mm=diameter, setting_mm=float(value), passed=passed,
                             samples=samples, installation=installation))
            if passed and chosen is None:
                chosen = candidate(diameter, float(value))
    report = dict(**search.model_dump(), original_mm=flat.radius_mm, original_diameter_mm=req.diameter_mm,
                  selected_mm=chosen.flats[index].radius_mm if chosen else None,
                  selected_diameter_mm=chosen.diameter_mm if chosen else None,
                  trials=rows, scope="discrete_samples_only", production_release=False)
    if chosen:
        report["seat_shift_mm"] = float(Decimal(str(report["selected_mm"]))-nominal)
        report["envelope_radius_change_mm"] = float((Decimal(str(chosen.diameter_mm))-original)/2)
        report["cylinder_volume_change_pct"] = ((chosen.diameter_mm/req.diameter_mm)**2-1)*100
    return chosen, report
