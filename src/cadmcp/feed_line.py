"""One rigid refill of a finite train on a replacement two-shoulder rail."""
import base64
from hashlib import sha256
from itertools import combinations

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .feed_index import _move, _path, _pin_trial, _pins, _scene
from .feed_seat import FeedSeat, _common_plate, _drawing, _part, _screen
from .feed_split import FeedSplit, split_station
from .ir import PartSpec
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Coordinate, Length
from .learn.step_pair import _bounds, _common, _mounted, _read, _require_solid
from .learn.translation import check_translation
from .pin_interlock import PinInterlock, screen_pin_interlock
from .top_station import FeedProxy


class FeedLine(Strict):
    basis: Label = Field(description="同型件替换依据，队列刚性等距、同向、无偏摆假设与上游截断范围")
    feed: FeedSeat
    floor_pitch_mm: Length
    rail_no: Label
    rail_length_mm: Length
    rail_holes_z_mm: tuple[Coordinate, Coordinate] = Field(description="沿送料绝对坐标递增的两个试装孔中心")
    seam_mm: Length
    neighbors: dict[Label, FeedProxy] = Field(min_length=1, max_length=12,
        description="逐件试保留的旧周边实体，原槽和原导轨由新板、长轨替换")
    advance_mm: Length
    split: FeedSplit | None = None
    interlock: PinInterlock | None = None

    @model_validator(mode="after")
    def limits(self):
        f = self.feed
        i = f.indexing
        if not i or self.advance_mm not in i.advances_mm or i.max_follow_mm >= i.refill_pitch_mm:
            raise ValueError("register the extraction stroke and limit follower travel to one pitch")
        if self.rail_no.casefold() == f.part_no.casefold() or self.rail_length_mm < f.length_mm:
            raise ValueError("require a distinct long rail")
        if self.seam_mm <= 2*f.registration_error_yz_mm[1]+1e-6:
            raise ValueError("registration errors consume the seam")
        a, b = self.rail_holes_z_mm
        end = f.support_center_mm[2]-f.length_mm/2-self.seam_mm
        r = f.recess_mm/2
        if min((f.length_mm-self.floor_pitch_mm)/2-r, self.floor_pitch_mm-2*r,
               a-end+self.rail_length_mm-r, end-b-r, b-a-2*r,
               f.thickness_mm-f.depth_mm-f.depth_error_mm-f.recess_depth_mm) < f.min_web_mm:
            raise ValueError("insufficient floor or mounting edge material")
        if self.split:
            self.split.check(self)
        return self


def _build(q, width, rail):
    from .learn.channel_export import channel_solid, export_channel
    from .learn.step_change import _difference

    f = q.feed
    x, y, z = f.support_center_mm
    section = None
    if rail:
        z -= (q.rail_length_mm+f.length_mm)/2+q.seam_mm
        f = f.model_copy(update=dict(length_mm=q.rail_length_mm, part_no=q.rail_no,
                                     support_center_mm=(x, y, z)))
        if q.split:
            f = f.model_copy(update=dict(thickness_mm=q.split.rail_thickness_mm))
        a, b = q.rail_holes_z_mm
        spec = _part(f, width, b-a).model_dump()
        spec.update(name="FeedRail", title="双肩补料直轨")
        spec["parameters"]["OriginX"] = a-z
        spec["features"][1]["positions"] = [["OriginX", 0], ["OriginX+PitchX", 0]]
        part = PartSpec.model_validate(spec)
        section = b-z
    else:
        part = _part(f, width, q.floor_pitch_mm)
    resolved = resolve_part(part)
    spec, rules = _drawing(f, part, resolved, section_mm=section, preview=q.split is not None)
    if rail and q.split and rules["warnings"]:
        from .errors import CadError
        for scale in (.8, 2/3, .5, .4, .25):
            try:
                alt, check = _drawing(f, part, resolved, section_mm=a-z, scale=scale, preview=True)
            except CadError as exc:
                if "cannot fit" not in str(exc):
                    raise
                continue
            if check["passed"] and not check["warnings"]:
                spec, rules = alt, check
                break
    proof = export_channel(resolved)
    data = base64.b64decode(proof["step_base64"])
    saved = _read(data)
    if (sha256(data).hexdigest() != proof["sha256"] or len(proof["mount_readback"]) != 2
            or not _difference(channel_solid(resolved), saved)["same_solid"]):
        raise ValueError("carrier changed on STEP readback")
    pose = [[0., 0., 1., x-f.thickness_mm], [0., -1., 0., y], [1., 0., 0., z]]
    return (dict(spec=spec, rules=rules, step=proof, pose_mm=pose),
            _mounted(saved, pose), _common_plate(f, width, floor=True))


def _support(f, work, cores, count):
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound

    from .learn.feed_advance import _common_support
    from .learn.tripod import _centroid

    carrier, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(carrier)
    for body in cores:
        builder.Add(carrier, body)
    _, y, z = _centroid(work)
    pitch = f.indexing.refill_pitch_mm
    intervals = []

    def prove(n, a, b, depth):
        dz = a-n*pitch
        trial = _common_support(_move(work, dz), carrier, f.support_center_mm[0], b-a,
                                [y, z+dz], list(f.center_error_yz_mm))
        ok = trial["supported"] and trial["area_mm2"] >= f.min_area_mm2
        if not ok and depth:
            mid = (a+b)/2
            prove(n, a, mid, depth-1)
            prove(n, mid, b, depth-1)
            return
        intervals.append(dict(piece=n, start_mm=a, end_mm=b, sufficient=ok,
                              **{k: trial[k] for k in ("area_mm2", "margin_mm", "reason", "patches")}))

    for n in range(1, count+1):
        prove(n, 0., pitch, 4)
    return dict(intervals=intervals, sufficient=all(t["sufficient"] for t in intervals),
                min_area_mm2=min(t["area_mm2"] for t in intervals),
                min_margin_mm=min((t["margin_mm"] for t in intervals if t["margin_mm"] is not None), default=None))


def _return_witness(i, pin, y, rear):
    # Positive witnesses only. Missing a collision at these poses proves nothing.
    pins = _pins(i, pin, y)
    hits = []
    for fraction in (.5, .25, .75, .125, .875):
        dz = i.refill_pitch_mm*fraction
        incoming = _move(rear, dz)
        overlap = {k: _common(body, incoming) for k, body in pins.items()}
        if any(overlap.values()):
            hits.append(dict(travel_mm=dz, overlap_mm3=overlap))
            break
    return dict(status="collision" if hits else "unresolved", witnesses=hits, safe_return_verified=False)


def _refill_log(q, objects, queue, layout):
    """Keep occurrence identity when the successor occupies its predecessor's exact volume."""
    from .learn.step_change import _difference

    idx = q.feed.indexing
    keys = list(queue)
    moved = []
    after = {k: body for k, body in objects.items() if k != "Product"}
    for n, key in enumerate(keys):
        slot = keys[n-1] if n else "Product"
        body = _move(objects[key], idx.refill_pitch_mm)
        # A simple spatial set comparison would report only a missing tail.
        # Verify the occupied slot by solid difference, then bind the
        # occurrence to that pose via its own independent STEP readback.
        if not _difference(objects[slot], body)["same_solid"]:
            raise ValueError("refill changed slot geometry or pitch")
        after[key] = body
        moved.append(dict(occurrence=key, destination_slot=slot, delta_z_mm=idx.refill_pitch_mm,
                          start_mm=layout["bounds_mm"][key], slot_shape_verified=True))
    saved = _scene(after)
    for row in moved:
        row["end_mm"] = saved["bounds_mm"][row["occurrence"]]
    return dict(scope="hypothetical_refill_endpoints_only", native_execution=False,
                native_sha256=q.feed.product.native_sha256, configuration=q.feed.product.configuration,
                step_sha256=q.feed.product.sha256, before_sha256=layout["sha256"],
                after_sha256=saved["sha256"], removed=["Product"], moved=moved, added=[],
                vacated_slot=keys[-1], stationary_at_end=sorted(set(after)-set(queue))), saved


def trial_feed_line(q, product, load):
    from .learn.contact_sweep import contact_sweep
    from .learn.feed_advance import inspect_slide
    from .learn.tripod import _centroid

    def placed(ref):
        return _mounted(_require_solid(load(ref)), ref.drive_from_proxy_mm[:3])

    f = q.feed
    idx = f.indexing
    pitch = idx.refill_pitch_mm
    work = _mounted(_require_solid(product), f.drive_from_product_mm[:3])
    center = _centroid(work)
    old = [placed(ref) for ref in (f.rear, f.following, *f.upstream)]
    old_parts = dict(Original=placed(f.original), Track=placed(f.track))
    count = len(old)
    issues = []
    out = dict(scope="one_rigid_index_identical_parts_replacement_rail", status="hold", issues=issues,
               queue_count=count, product_sha256=f.product.sha256, motion_authorized=False, jobs=[],
               production_release=False, purchase_authorized=False, native_verified=False,
               pending=["queue_drive_and_rotation", "lateral_and_upper_retention", "tail_supply",
                        "seam_height_and_flatness", "rail_attachment_and_deflection", "load_and_loss_of_power",
                        "stop_and_sensor", "native_drawings", "manufacture_installation_cost"])
    _, rows = _screen(f, work, center, floor=True)
    eligible = [r for r in rows if not r["issues"]]
    if not eligible:
        return dict(out, reason="no_supported_channel", trials=rows)
    best = max(eligible, key=lambda r: (r["common_support"]["area_mm2"], r["side_mm"]))
    width = best["width_mm"]
    out["channel"] = best
    out["rail"], rail, rail_core = _build(q, width, True)
    out["seat"], plate, seat_core = _build(q, width, False)
    if not all(out[k]["rules"]["passed"] for k in ("rail", "seat")):
        issues.append("drawing_rules")
    fixed = dict(Stand=placed(idx.platform), Stop=_move(placed(idx.stop), idx.stop_shift_mm),
                 Sensor=_move(placed(idx.sensor), idx.sensor_shift_mm))
    supports = dict(Plate=plate, Rail=rail)
    queue = {("Rear" if n == 1 else f"Rear{n}"): _move(work, -n*pitch) for n in range(1, count+1)}
    neighbors = {key: placed(ref) for key, ref in q.neighbors.items()}
    cores = [seat_core, rail_core]
    guides = {}
    if q.split:
        report, core, guides = split_station(q, work, width, supports, fixed, neighbors, count*pitch, best["floor_mm"])
        out["split"] = report
        issues.extend(report["issues"])
        cores.append(core)
    objects = dict(**fixed, **supports, **guides, Product=work, **queue)
    low, high = _bounds(work)
    gap = pitch-(high[2]-low[2])
    out.update(initial_gap_mm=gap, gap_lower_mm=gap-idx.axial_error_mm,
               lift_gap_lower_mm=gap+q.advance_mm-idx.max_follow_mm-idx.axial_error_mm)
    if out["gap_lower_mm"] <= idx.running_gap_mm+1e-6:
        issues.append("pitch")
    if out["lift_gap_lower_mm"] <= f.queue_gap_mm+1e-6:
        issues.append("lift_gap")
    out["static_overlap_mm3"] = {a+"/"+b: v for (a, s), (b, t) in combinations({**fixed, **supports}.items(), 2)
                                 if (v := _common(s, t))}
    if out["static_overlap_mm3"]:
        issues.append("static_overlap")
    # Each rigid copy traverses a consecutive closed subinterval of the same path.
    # Sweeping one copy through their union covers all copies and every seam crossing.
    tail = -count*pitch
    path = [(0., 0., tail), (0., 0., 0.)]
    route = out["route"] = check_translation({"Product": work}, fixed, path, idx.running_gap_mm, 160)
    if route["status"] != "clear":
        issues.append("refill_fixtures")
    out["support"] = _support(f, work, cores, count)
    if not out["support"]["sufficient"]:
        issues.append("continuous_support")
    checks = out["support_sweeps"] = {}
    for name, body in supports.items():
        checks[name] = contact_sweep(body, work, (0., 0., -tail), curve_budget=128)
        if checks[name]["status"] not in {"box_separated", "no_nominal_overlap"}:
            issues.append(name)
    out["slide"] = inspect_slide(work, seat_core, q.advance_mm, center, f.center_error_yz_mm)
    if not out["slide"]["supported"] or out["slide"]["area_mm2"] < f.min_area_mm2:
        issues.append("slide_support")
    end = _move(work, q.advance_mm)
    out["plate_slide"] = contact_sweep(plate, work, (0., 0., -q.advance_mm), curve_budget=96)
    out["plate_lift"] = contact_sweep(plate, end, (-f.lift_mm, 0., 0.), curve_budget=96)
    if any(out[k]["status"] not in {"box_separated", "no_nominal_overlap"} for k in ("plate_slide", "plate_lift")):
        issues.append("plate_path")
    y = f.support_center_mm[1]
    gates = out["gates"] = []
    for pin in idx.pins:
        gate = _pin_trial(idx, pin, y, objects)
        gates.append(gate)
        if gate["issues"]:
            continue
        closed = _pins(idx, pin, y, idx.pin_error_mm)
        opened = {k: _mounted(v, translate(idx.retract_mm, 0., 0.)[:3], copy=False) for k, v in closed.items()}
        gate["refill"] = check_translation({"Product": work}, opened, path, idx.running_gap_mm, 128)
        obstacles = dict(**fixed, **guides, **closed, **{k: v for k, v in supports.items() if k != "Plate"})
        gate["extract"] = _path(work, obstacles, q.advance_mm, f.lift_mm, idx.running_gap_mm)
        if any(gate[k]["status"] != "clear" for k in ("extract", "refill")):
            gate["issues"].append("path")
    choices = [j for j, g in enumerate(gates) if not g["issues"]]
    if choices:
        j = out["gate_index"] = max(choices, key=lambda k: min(gates[k]["insertion_gaps_mm"].values()))
        pin = idx.pins[j]
        out["premature_return"] = _return_witness(idx, pin, y, queue["Rear"])
        issues.append("return_interlock_required")
        from .learn.pin_return import inspect_pin_return
        pins = _pins(idx, pin, y)
        opened = {k: _mounted(v, translate(idx.retract_mm, 0., 0.)[:3], copy=False) for k, v in pins.items()}
        out["pin_return"] = inspect_pin_return(work, opened, pitch, count, idx.retract_mm,
                                               idx.pin_error_mm, idx.running_gap_mm)
        if q.interlock:
            out["interlock"] = screen_pin_interlock(q.interlock, out["pin_return"])
        objects.update(pins)
    else:
        issues.append("no_pin_pair")
    out["neighbors"] = {}
    for key, body in neighbors.items():
        row = out["neighbors"][key] = dict(
            original_overlap_mm3={k: _common(body, s) for k, s in old_parts.items()},
            historical_queue_mm3=[_common(body, s) for s in old],
            replacement_queue_mm3=[_common(body, s) for s in queue.values()],
            replacement_rail_mm3=_common(body, rail),
            refill=check_translation({"Product": work}, {key: body}, path, idx.running_gap_mm, 128))
        if q.split:
            row["scope"] = "legacy_before_split"
        elif row["replacement_rail_mm3"] or any(row["replacement_queue_mm3"]) or row["refill"]["status"] != "clear":
            issues.append("neighbor:"+key)
    out["layout"] = _scene(objects)
    out["layout"]["excludes_neighbors"] = not q.split
    if choices and not (set(issues)-{"return_interlock_required"}-{f"neighbor:{k}" for k in q.neighbors}):
        out["step_log"], out["after"] = _refill_log(q, objects, queue, out["layout"])
        out["after"]["excludes_neighbors"] = not q.split
    return out
