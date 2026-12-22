"""Check wrong or mixed fingers against measured, centred parallel jaw trials."""
import itertools
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .jaw_contact import _patch, drive_differences
from .jaw_fit import EPS, JawFit, JawReadback, Size, design_jaws, verify_jaws
from .jaw_pickup import JawPickup, _down, _planes, _q, _up
from .learn.step_pair import _bounds, _common, _mounted, _overlap


class MountedJaw(JawFit):
    pickup: JawPickup
    readback: JawReadback
    contact: None = None
    observation: None = None
    opening_mm: None = None
    reach_mm: None = None


class LengthReading(Strict):
    expected_part_no: Label
    minus_mm: Size
    plus_mm: Size


class Changeover(Strict):
    basis: Label = Field(description="确认共用气爪、取料姿态、单侧位置和夹指总长读数的偏差依据")
    trials: list[MountedJaw] = Field(min_length=2, max_length=4)
    position_error_mm: Size = Field(description="单侧位置读数及其他未计入工件 error_mm 的不确定度上界")
    length_error_mm: Size = Field(description="沿气爪 X 测量单只夹指总长，含制造、定位和测量偏差的单侧上界")
    reading: LengthReading | None = None

    @model_validator(mode="after")
    def identifiers(self):
        numbers = [t.part_no for t in self.trials]
        if len(set(k.casefold() for k in numbers)) != len(numbers):
            raise ValueError("require distinct jaw part numbers")
        if self.reading and self.reading.expected_part_no not in numbers:
            raise ValueError("unknown jaw required for this changeover")
        if any(len(t.pickup.products) != 1 for t in self.trials):
            raise ValueError("register one reference product pose per installed trial")
        if len({(t.drive.configuration, t.mouth_mm, t.pickup.travel_mm) for t in self.trials}) != 1:
            raise ValueError("compare the same drive configuration, interface and outward travel")
        if len({t.readback.finger.native_sha256 for t in self.trials}) != len(numbers):
            raise ValueError("duplicate finger file in changeover study")
        return self


def _limits(work, x, z):
    """Extremes of material in a rectangular XZ footprint, not of the whole workpiece."""
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    lo, hi = _bounds(work)
    if x[0] > hi[0]+EPS or x[1] < lo[0]-EPS or z[0] > hi[2]+EPS or z[1] < lo[2]-EPS:
        return None
    clip = BRepPrimAPI_MakeBox(gp_Pnt(x[0], lo[1]-1, z[0]), gp_Pnt(x[1], hi[1]+1, z[1])).Shape()
    volume, region = _overlap(work, clip)
    if not volume:
        raise ValueError("cannot distinguish a missed footprint from tangency")
    a, b = _bounds(region)
    return -a[1], b[1]


def _touch(work, finger, sign, params, backing, intended):
    """First touch while closing from outside. The land footprint nests inside the full toe."""
    low, high = _bounds(finger)
    start, end = low[0], low[0]+params["Toe"]
    if _bounds(work)[1][0] >= end-EPS:
        raise ValueError("workpiece reaches the heel of the other finger")
    regions = [("backing", end, low[2], high[2], backing)]
    if "LandH" in params:
        half = params["LandW"]/2
        center = (low[2]+high[2])/2
        regions.append(("land", start+params["LandL"], center-half, center+half, backing-params["LandH"]))
    stops = []
    for label, right, bottom, top, y in regions:
        limits = _limits(work, (start, right), (bottom, top))
        if limits is not None:
            extreme = limits[int(sign > 0)]
            stops.append((extreme-y, label, sign*extreme))
    if not stops:
        raise ValueError("finger misses the registered product")
    at = max(row[0] for row in stops)
    moved = _mounted(finger, translate(0, sign*at, 0)[:3])
    if _common(work, moved) > EPS:
        raise ValueError("contact prediction contradicts solid overlap")
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    distance = BRepExtrema_DistShapeShape(moved, work)
    if (not distance.IsDone() or not distance.NbSolution() or distance.InnerSolution()
            or not math.isfinite(distance.Value()) or distance.Value() > EPS):
        raise ValueError("contact prediction not confirmed by measured shapes")
    areas = {}
    for step, label, edge in stops:
        if at-step <= EPS:
            areas[label] = _patch(list(_planes(work, sign, edge)),
                                  list(_planes(moved, -sign, edge)))["area_mm2"]
    target = _mounted(finger, translate(0, sign*intended, 0)[:3])
    return dict(side=sign, at_mm=at, nominal_plane_mm2=sum(areas.values()), regions_mm2=areas,
                offset_from_intended_mm=at-intended,
                overlap_at_intended_mm3=_common(work, target))

def _band(value, error):
    return [_down(_q(value)-error), _up(_q(value)+error)]


def _readings(windows, reading):
    checks = []
    for side, value in [("minus", reading.minus_mm), ("plus", reading.plus_mm)]:
        matches = [k for k, (lo, hi) in windows.items() if lo <= value <= hi]
        status = ("no_match" if not matches else "ambiguous" if len(matches) != 1
                  else "expected_length" if matches[0] == reading.expected_part_no else "unexpected_length")
        checks.append(dict(side=side, reading_mm=value, matches=matches, status=status))
    return dict(expected=reading.expected_part_no, checks=checks,
                both_lengths_consistent=all(row["status"] == "expected_length" for row in checks),
                identity_verified=False)


def _pairs(key, sides, intended, limit, uncertainty, required):
    """The first side to touch stops a coupled drive. Do not add independent contact areas."""
    correct = _band(intended, uncertainty)
    rows = []
    for minus, plus in itertools.product(sides, repeat=2):
        if minus == plus == key:
            continue
        pair = (sides[minus][0], sides[plus][1])
        row = dict(minus=minus, plus=plus, mixed=minus != plus)
        rows.append(row)
        if any("at_mm" not in side for side in pair):
            row["status"] = "unresolved"
            continue
        first = max(side["at_mm"] for side in pair)
        if not 0 <= first <= limit:
            row.update(status="outside_declared_travel", predicted_mm=first)
            continue
        window = _band(first, uncertainty)
        separation = max(_q(correct[0])-_q(window[1]), _q(window[0])-_q(correct[1]))
        simultaneous = abs(pair[0]["at_mm"]-pair[1]["at_mm"]) <= EPS
        row.update(status="nominal_contact", stop_mm=first, stop_window_mm=window,
                   correct_window_mm=correct, windows_overlap=separation <= 0,
                   window_separation_mm=float(separation),
                   first_sides=[r["side"] for r in pair if first-r["at_mm"] <= EPS],
                   simultaneous=simultaneous,
                   both_nominal_areas_met=simultaneous and min(r["nominal_plane_mm2"] for r in pair) >= required)
    return rows


def _measure_trial(req, load):
    drive, finger, work, records = load(req)
    key, = req.pickup.products
    item = req.pickup.products[key]
    report = design_jaws(req, drive, products={key: work})
    fingers = verify_jaws(req, report, drive, finger, records, products={key: work})
    if not report["readback"]["matched"] or report["rules"]["warnings"]:
        raise ValueError("need matched, seated, interference-free reference trials")
    sides = report["readback"]["fit"]["pickup"]["products"][key]["sides"]
    params = report["parameters"]
    backing = abs(report["seats_mm"][0][0][1])-params["StepIn"]
    lengths = []
    for pad in fingers:
        lo, hi = _bounds(pad)
        lengths.append(hi[0]-lo[0])
        if abs(lengths[-1]-params["Length"]) > EPS:
            raise ValueError("unexpected installed finger length")
    if abs(sides[0]["contact_at_mm"]-sides[1]["contact_at_mm"]) > EPS:
        raise ValueError("reference needs simultaneous centred contact")
    return dict(drive=drive, product=key, work=_mounted(work, item.drive_from_product_mm[:3]),
                fingers=fingers, parameters=params, backing=backing, sides=sides, lengths=lengths,
                intended=max(s["contact_at_mm"] for s in sides), item=item)


def check_changeover(req, load):
    installed, windows, sources = {}, {}, {}
    reference, plan = None, None
    for t in req.trials:
        row = _measure_trial(t, load)
        if reference is None:
            reference = row["drive"]
            plan = dict(bodies=[dict(box_mm=[*lo, *hi], dy_mm=0.) for lo, hi in map(_bounds, reference)])
        elif max(drive_differences(reference, row["drive"], plan)) > EPS:
            raise ValueError("drive solids or starting positions differ")
        key = t.part_no
        installed[key] = row
        low, high = min(row["lengths"]), max(row["lengths"])
        windows[key] = [_down(_q(low)-_q(req.length_error_mm)), _up(_q(high)+_q(req.length_error_mm))]
        sources[key] = dict(product=row["product"], drive_sha256=t.drive.native_sha256,
                            finger_sha256=t.readback.finger.native_sha256, assembly_sha256=t.readback.assembly_sha256,
                            product_sha256=row["item"].source.native_sha256, length_mm=row["lengths"])

    conflicts, separations = [], []
    for a, b in itertools.combinations(windows, 2):
        gap = max(_q(windows[a][0])-_q(windows[b][1]), _q(windows[b][0])-_q(windows[a][1]))
        separations.append(dict(parts=[a, b], gap_mm=float(gap)))
        if gap <= 0:
            conflicts.append([a, b])
    cases = {}
    for key, target in installed.items():
        item, intended = target["item"], target["intended"]
        sides = {}
        for other, trial in installed.items():
            results = []
            for sign, pad, known in zip((-1, 1), trial["fingers"], target["sides"], strict=True):
                try:
                    touch = _touch(target["work"], pad, sign, trial["parameters"], trial["backing"], intended)
                except (ValueError, RuntimeError) as exc:
                    if key == other:
                        raise
                    results.append(dict(side=sign, status="unresolved", reason=str(exc)))
                    continue
                if key == other and (abs(touch["at_mm"]-known["contact_at_mm"]) > EPS
                                     or abs(touch["nominal_plane_mm2"]-known["area_mm2"]) > EPS
                                     or touch["overlap_at_intended_mm3"] > EPS):
                    raise ValueError("reference witness contradicts measured pickup")
                results.append(touch)
            sides[other] = results
        uncertainty = _q(req.position_error_mm)+_q(item.error_mm)
        cases[key] = dict(product=target["product"], nominal_stop_mm=intended, separate_sides=sides,
                          minimum_area_mm2=item.min_area_mm2,
                          substitutions=_pairs(key, sides, intended, req.trials[0].pickup.travel_mm,
                                               uncertainty, item.min_area_mm2))
    return dict(basis=req.basis, sources=sources, length_windows_mm=windows, length_conflicts=conflicts,
                length_separations=separations, length_error_mm=req.length_error_mm,
                position_error_mm=req.position_error_mm,
                length_review=_readings(windows, req.reading) if req.reading else None,
                cases=cases, scope="centred_nominal_parallel_closing_only", identity_verified=False,
                motion_authorized=False, production_release=False, purchase_authorized=False,
                unresolved=["名义位姿未覆盖偏转、定位变化、夹持力、实际行程和联锁。",
                            "总长读数只用于排查错件，另验两侧图号、方向、紧固和实际接触。"])
