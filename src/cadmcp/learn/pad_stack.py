"""Trace partially covered table outlets into registered counterbores and pin probes."""
from decimal import Decimal
import hashlib
import math

from pydantic import Field, model_validator

from ..counterbore_joint import ScrewOption, minimum_thread_overlap
from ..catalogs.driver import DriverCatalog, plan_drivers
from ..ir.assembly_resolve import apply
from ..locator_envelope import LocatorReview
from ..ir.common import Strict
from ..joint_preload import Nonnegative, Positive, Source
from ..pin_span import PinSpan, PinStation, TrialPin, plan_pin_span
from .driver_access import DriverAccess, review_driver
from .pad_support import _boolean
from .step_pair import _bounds, _mounted, _read, _volume
from .step_scene import Occurrence
from .step_shoulders import measure_step_shoulders

_EPS = 1e-5


class PadStack(Strict):
    basis: Source
    carrier_file: Source
    carriers: list[Occurrence] = Field(min_length=1, max_length=64)
    pin_diameter_mm: Positive
    tap_pilot_mm: Positive
    pin_trials: list[TrialPin] = Field(min_length=1, max_length=64)
    inset_mm: Nonnegative
    stop_error_mm: Nonnegative
    through_overlap_min_mm: Positive
    blind_overlap_min_mm: Positive
    bottom_clearance_mm: Nonnegative
    screws: list[ScrewOption] = Field(min_length=1, max_length=64)
    grip_error_mm: Nonnegative
    table_error_mm: Nonnegative
    rear_clearance_mm: Nonnegative
    tap_entry_loss_mm: Nonnegative
    tap_end_loss_mm: Nonnegative
    minimum_thread_mm: Positive
    locator_review: LocatorReview | None = None
    driver_access: DriverAccess | None = None
    driver_catalog: DriverCatalog | None = None
    driver_obstacles: list[Occurrence] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def validate_stack(self):
        if abs(self.pin_diameter_mm-self.tap_pilot_mm) <= 2*_EPS:
            raise ValueError("ambiguous outlet diameters")
        for keys in ([x.id for x in self.carriers], [x.code for x in self.screws], [x.name for x in self.pin_trials]):
            if len({key.strip().casefold() for key in keys}) != len(keys):
                raise ValueError("duplicate stack identifier")
        if len({(x.file, x.sha256) for x in self.carriers}) != 1:
            raise ValueError("expected repeated instances of one carrier STEP")
        if self.locator_review and self.locator_review.bolt_fit and not self.locator_review.limits:
            raise ValueError("bolt fit requires locator limits")
        if self.driver_access and self.driver_catalog:
            raise ValueError("choose one driver review mode")
        if (self.driver_access or self.driver_catalog) and not (self.locator_review and self.locator_review.bolt_fit):
            raise ValueError("driver access requires bolt fit")
        if self.driver_obstacles and not (self.driver_access or self.driver_catalog):
            raise ValueError("driver obstacles require driver access")
        ids = [o.id.strip().casefold() for o in self.carriers + self.driver_obstacles]
        if not all(ids) or len(set(ids)) != len(ids):
            raise ValueError("duplicate or blank driver scene identifier")
        return self


def _d(x):
    return Decimal(str(x))


def _screw(req, web, thickness, screw):
    grip = _d(web)
    tap = _d(thickness)-_d(req.table_error_mm)
    if grip <= _d(req.grip_error_mm) or tap <= 0:
        raise ValueError("nonpositive stack limit")
    inset = grip-_d(req.grip_error_mm)+tap-_d(screw.length_mm)-_d(screw.length_error_mm)
    overlap = minimum_thread_overlap(req, screw, grip, tap)
    reasons = []
    if inset < _d(req.rear_clearance_mm):
        reasons.append("rear_clearance")
    if overlap < _d(req.minimum_thread_mm):
        reasons.append("thread_overlap")
    return dict(code=screw.code, rear_inset_min_mm=float(inset), thread_min_mm=float(overlap), reasons=reasons)


def _probe(solid, center, diameter, height):
    """First material encountered by the full-diameter flat end, excluding any cone tip."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axis = gp_Ax2(gp_Pnt(*center), gp_Dir(0, 0, 1))
    pin = BRepPrimAPI_MakeCylinder(axis, diameter/2, height).Shape()
    common = _boolean(BRepAlgoAPI_Common(solid, pin))
    if _volume(common) <= 1e-9:
        raise ValueError("no positive pin-end obstruction at registered opening")
    depth = _bounds(common)[0][2]-center[2]
    if depth <= _EPS:
        raise ValueError("pin probe blocked at carrier face")
    return round(depth, 6)


def _register(occ, shape, seats):
    solid = _mounted(shape, occ.pose)
    low, high = _bounds(solid)
    mounts = []
    for row in seats:
        if len(row["exits_mm"]) != 1 or len(row["entries_mm"]) != 1:
            continue
        exit_pt = apply(occ.pose, row["exits_mm"][0])
        shoulder = apply(occ.pose, row["shoulder_mm"])
        entry = apply(occ.pose, row["entries_mm"][0])
        if (math.dist(exit_pt[:2], shoulder[:2]) <= _EPS and math.dist(exit_pt[:2], entry[:2]) <= _EPS
                and abs(exit_pt[2]-low[2]) <= _EPS and exit_pt[2] < shoulder[2] < entry[2]):
            mounts.append((exit_pt, round(shoulder[2]-exit_pt[2], 6), row["bore_diameter_mm"],
                           shoulder, row["seat_diameter_mm"], entry))
    return dict(solid=solid, low=low, high=high, mounts=mounts)


def _top(pose, bores, outlet):
    matches = []
    for pair in bores:
        if len(pair) != 2:
            continue
        for a, b in (pair, pair[::-1]):
            start, end = (apply(pose, p["rim_center_mm"]) for p in (a, b))
            if (math.dist(start, outlet["center_mm"]) <= _EPS and math.dist(start[:2], end[:2]) <= _EPS
                    and end[2] > start[2] and all(abs(p["pilot_diameter_mm"]-outlet["diameter_mm"]) <= _EPS
                                                 for p in pair)):
                matches.append((end, round(end[2]-start[2], 6)))
    if len(matches) != 1:
        raise ValueError("expected one complete vertical table bore per covered outlet")
    return matches[0]


def _driver_scene(mounted, obstacles, table_id, sources):
    scene = dict(mounted)
    cache = {}
    for occ in obstacles:
        if occ.id.strip().casefold() == table_id.strip().casefold() or occ.id in scene:
            raise ValueError("duplicate driver scene identifier")
        data = sources.get((occ.file, occ.sha256))
        if not data or hashlib.sha256(data).hexdigest() != occ.sha256:
            raise ValueError("driver obstacle missing or digest mismatch")
        if occ.sha256 not in cache:
            cache[occ.sha256] = _read(data)
        solid = _mounted(cache[occ.sha256], occ.pose)
        low, high = _bounds(solid)
        scene[occ.id] = dict(solid=solid, low=low, high=high, kind="obstacle")
    return scene


def review_stack(report, table, table_data, stack, carrier_data, obstacle_data=None):
    raw = measure_step_shoulders(carrier_data)
    if raw["sha256"] != stack.carriers[0].sha256:
        raise ValueError("carrier digest mismatch")
    table_raw = measure_step_shoulders(table_data)
    if table_raw["sha256"] != table.sha256 or table.id in {occ.id for occ in stack.carriers}:
        raise ValueError("table digest or identity mismatch")
    bores = table_raw["plane_to_plane_bores"]
    shape = _read(carrier_data)
    if len(stack.carriers) != len(report["pads"]):
        raise ValueError("expected a carrier for each pad")
    if len(stack.carriers)*len(raw["candidates"]) > 4096:
        raise ValueError("too many seat occurrences")
    mounted = {occ.id: _register(occ, shape, raw["candidates"]) for occ in stack.carriers}
    stations, bolts, used, centers = [], [], set(), []
    for pad in report["pads"]:
        pins, seats = [], []
        if abs(pad["residual_mm2"]) > _EPS:
            raise ValueError("unexplained back-face loss outside the covered openings")
        for outlet in pad["covered_table_bores"]:
            top, thickness = _top(table.pose, bores, outlet)
            if any(math.dist(top, pt) <= _EPS for pt in centers) or len(centers) >= 512:
                raise ValueError("duplicate or excessive covered outlets")
            centers.append(top)
            if thickness <= stack.table_error_mm:
                raise ValueError("nonpositive minimum table thickness")
            if abs(outlet["diameter_mm"]-stack.pin_diameter_mm) <= _EPS:
                pins.append((top, thickness))
                continue
            if abs(outlet["diameter_mm"]-stack.tap_pilot_mm) > _EPS:
                raise ValueError("unclassified covered opening")
            hits = [(key, mount) for key, body in mounted.items() for mount in body["mounts"]
                    if math.dist(mount[0], top) <= _EPS]
            if len(hits) != 1:
                raise ValueError("counterbore registration missing or ambiguous")
            key, (exit_pt, web, dia, shoulder, seat_dia, entry) = hits[0]
            seats.append(key)
            bolts.append(dict(carrier=key, center_mm=top, grip_mm=web, table_mm=thickness,
                              entry_mm=entry, seat_depth_mm=round(entry[2]-shoulder[2], 6),
                              exit_mm=exit_pt, shoulder_mm=shoulder, seat_diameter_mm=seat_dia,
                              clearance_diameter_mm=dia, flush_length_mm=round(web+thickness, 6),
                              trials=[_screw(stack, web, thickness, option) for option in stack.screws]))
        if not pins or len(set(seats)) != 1 or seats[0] in used:
            raise ValueError("expected pin and screw outlets under one distinct carrier")
        key = seats[0]
        used.add(key)
        body = mounted[key]
        for i, (center, thickness) in enumerate(pins):
            if abs(body["low"][2]-center[2]) > _EPS:
                raise ValueError("pin opening not on registered mounting plane")
            depth = _probe(body["solid"], center, stack.pin_diameter_mm, body["high"][2]-center[2])
            name = f"{key}-{i+1}"
            stations.append(PinStation(name=name, through_mm=(thickness-stack.table_error_mm,
                thickness+stack.table_error_mm), gap_mm=(0., 0.), blind_wall_min_mm=depth,
                rear_clearance_mm=stack.rear_clearance_mm, through_overlap_min_mm=stack.through_overlap_min_mm,
                blind_overlap_min_mm=stack.blind_overlap_min_mm, bottom_clearance_mm=stack.bottom_clearance_mm))
            pad.setdefault("pin_probes", []).append(dict(name=name, center_mm=center, depth_mm=depth))
        pad["carrier"] = key
        if stack.locator_review:
            from .locator_walls import measure_locators

            pad["locators"] = measure_locators(body["solid"], pad["pin_probes"], stack.pin_diameter_mm,
                                                stack.locator_review.limits)
            if stack.locator_review.bolt_fit:
                from ..carrier_translation import joint_translation

                pad["joint_translation"] = joint_translation(
                    pad["locators"], bolts[-len(seats):], stack.locator_review.limits, stack.locator_review.bolt_fit)
    if len(stations)*len(stack.pin_trials) > 8192 or len(bolts)*len(stack.screws) > 8192:
        raise ValueError("split oversized pad stack review")
    if stack.locator_review:
        locators = [p["locators"] for p in report["pads"]]
        if any(not r["aligned"] for r in locators):
            report["issues"].append("locator_slot_direction_review")
        if not stack.locator_review.limits:
            report["issues"].append("locator_limits_missing")
        elif any(r["status"] != "positive_margin" for r in locators):
            report["issues"].append("locator_clearance_review")
        elif any(r["centered_status"] != "positive_margin" for r in locators):
            report["issues"].append("locator_translation_required_or_centered_limit")
        if stack.locator_review.bolt_fit:
            shifts = [p["joint_translation"] for p in report["pads"]]
            if any(s["adjustable_status"] != "positive" for s in shifts):
                report["issues"].append("joint_translation_review")
            if any(s["fixed"]["status"] != "positive" for s in shifts):
                report["issues"].append("fixed_translation_review")
            report["unverified"].extend(["other_translation_constraints", "assembly_sequence", "installed_pin_fit"])
        else:
            report["unverified"].extend(["locator_translation_constraints", "installed_pin_fit"])
    if stack.driver_access or stack.driver_catalog:
        work = len(bolts)*(len(mounted)+len(stack.driver_obstacles))
        if work > 512 or (stack.driver_catalog and work*len(stack.driver_catalog.options) > 4096):
            raise ValueError("split oversized driver review")
        scene = _driver_scene(mounted, stack.driver_obstacles, table.id, obstacle_data or {})
        # Tools follow the table tap. Bound carrier motion relative to it
        # by the first pin disk, including the measured datum offset.
        shifts = []
        for pad in report["pads"]:
            loc = pad["locators"]
            first = loc["seats"][0]
            shifts.append(math.dist(first["center_mm"][:2], first["pin_mm"][:2])
                          + max(0., loc["round_radial_mm"]))

        def inspect(bolt, geometry, gap=0.):
            return review_driver(bolt, scene, stack.locator_review.bolt_fit, geometry, max(shifts), gap)

        if stack.driver_catalog:
            plan = plan_drivers(stack.driver_catalog, bolts, inspect)
            report["driver_plan"] = plan
            if not plan["selection"]:
                report["issues"].append("driver_selection_review")
            report["unverified"].extend(["torque_specification", "tool_calibration", "extension_stiffness", "tool_cost"])
        else:
            for bolt in bolts:
                bolt["driver"] = inspect(bolt, stack.driver_access)
            if any(b["driver"]["reasons"] for b in bolts):
                report["issues"].append("driver_access_review")
        pending = "unlisted_obstacles" if stack.driver_obstacles else "noncarrier_obstacles"
        report["unverified"].extend(["driver_engagement", pending, "driver_error_budget"])
    pin_result = plan_pin_span(PinSpan(basis=stack.basis, inset_mm=stack.inset_mm,
        stop_error_mm=stack.stop_error_mm, stations=stations, candidates=stack.pin_trials))
    report["stack"] = dict(basis=stack.basis, carrier_sha256=raw["sha256"],
        assumptions=stack.model_dump(mode="json", exclude={"carrier_file"}), screws=bolts, pins=pin_result,
        screened_codes_scope="axial_only",
        screened_codes=[s.code for i, s in enumerate(stack.screws) if all(not b["trials"][i]["reasons"] for b in bolts)],
        assumption="flush_mount_full_through_tap_centered_flat_pin",
        unverified=["actual_hardware", "thread_form", "head_and_root_fit", "pin_side_support", "retention", "loads"])
    return report
