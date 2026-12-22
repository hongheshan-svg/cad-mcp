"""Pair a screened screw with a hex driver and check straight withdrawal."""
import math

from pydantic import Field, model_validator

from .axial_neighbors import AxialNeighbors
from .selection_order import screening_only
from .socket_sweep import SocketSweep, plan_socket_sweep
from .counterbore_joint import CounterboreJoint, _axial_budget, plan_counterbore_joint, rank_screws
from .ir import PartSpec
from .joint_preload import JointPreload, PreloadInputs, screen_preload_options
from .ir.assembly import ComponentSpec
from .ir.common import Strict
from .slot_layout import Allowance, Length, _d
from .socket_access import SocketAccess, SocketInputs, plan_socket_access


class CounterboreTooling(SocketInputs):
    neighbors: AxialNeighbors | None = None
    bore_min_mm: Length
    offset_max_mm: Allowance
    head_diameter_max_mm: Length
    follow_mm: Length
    alternate_follow_mm: list[Length] = Field(
        default_factory=list, max_length=8, description="另行比较的可用随动行程，逐项重算工具与邻件，仅供试算")

    @model_validator(mode="after")
    def distinct_strokes(self):
        if len(set([self.follow_mm, *self.alternate_follow_mm])) != len(self.alternate_follow_mm) + 1:
            raise ValueError("provide distinct follow strokes")
        return self


class SocketTrial(Strict):
    joint: CounterboreJoint
    access: SocketAccess

    @model_validator(mode="after")
    def direct(self):
        a, j = self.access, self.joint
        if a.straight_start_mm or a.straight_end_mm >= j.head_height_mm:
            raise ValueError("expected a blind straight hex socket starting at the head face")
        if 2*a.socket_flats_min_mm/math.sqrt(3) >= j.head_diameter_mm:
            raise ValueError("hex corners reach the head rim")
        if (not a.removal or len(a.layers) != 1 or a.fixtures or a.preassembly_excludes
                or any(len(d.tail) != 1 for d in a.drivers)):
            raise ValueError("expected one common counterbore passage, removal and one handle per driver")
        seat = a.layers[0]
        site = j.sites[0]
        if (seat.bore_min_mm > site.seat_diameter_mm
                or _d(seat.span_mm[1]) < _d(site.seat_depth_mm)-_d(j.head_height_mm)+_d(j.recess_allowance_mm)
                or seat.offset_max_mm < max(a.centering_mm, j.radial_allowance_mm)
                or a.removal.head_diameter_max_mm < j.head_diameter_mm):
            raise ValueError("passage or head envelope understates the joint")
        return self


def _hexagon(flats):
    return dict(shape="polygon", points=[
        [round(flats/math.sqrt(3)*fn(i*math.pi/3), 9) for fn in (math.cos, math.sin)] for i in range(6)])


def _circle(d):
    return dict(shape="circle", diameter=d)


def _solid(j, name, diameter, height, extension, length, pocket=None):
    features = [] if pocket is None else [pocket]
    features.append(dict(feature="boss", name="Extension", face="top", profile=extension, height=length))
    return PartSpec(name=name, part_no="TEST-"+name, title="试装模型"+name,
                    properties={"ReviewStatus": "HOLD 禁止投产"}, material=j.gauge_material,
                    material_density_kg_m3=j.gauge_density_kg_m3,
                    base=dict(type="extrude", profile=_circle(diameter), thickness=height),
                    features=features).model_dump(mode="json")


def _place(name, index, site, reach):
    # Both local +Z axes point inward. Tool origin is the outer end of the handle.
    x, y, z = site.inward
    rx = math.degrees(math.atan2(math.hypot(x, y), z))
    rz = math.degrees(math.atan2(x, -y)) if x or y else 0.
    where = [p-n*reach for p, n in zip(site.entry_mm, site.inward)]
    component = ComponentSpec(id=f"{name}_{index}", source="part:"+name,
                              place=dict(mode="offset_csys", offset=where, rotate=[rx, 0., rz]))
    return component.model_dump(mode="json")


def _withdrawal(j, a, driver):
    """Translate at fixed phase with the screw seated, independent of screw follow."""
    handle, = driver.tail
    travel = a.withdrawal_mm
    margin = (_d(travel) - _d(a.insertion_mm) - _d(a.depth_error_mm)
              - _d(a.layers[0].span_mm[1]))
    result = dict(status="hold", travel_mm=travel, exit_margin_mm=float(margin),
                  screw_fixed=True, nominal_geometry=True, probe=None, components=[],
                  withdrawn_components=[], production_release=False)
    # A cylindrical handle sweeps over the retreating hex only if it
    # contains all six corners. Otherwise this union would miss material.
    if handle.diameter_max_mm < 2*driver.flats_max_mm/math.sqrt(3):
        return dict(result, reason="handle_smaller_than_hex_corners")
    name = j.prefix+"Pull"
    probe = _solid(j, name, handle.diameter_max_mm, handle.length_mm+travel,
                   _hexagon(driver.flats_max_mm), driver.straight_mm)
    probe["title"] = "固定螺钉工具直退包络"
    probe["properties"]["ReviewStatus"] = "空间检查专用，禁止投产或计入产品明细"
    result["probe"] = probe
    for i, site in enumerate(j.sites, 1):
        end = (site.web_mm + j.head_height_mm + handle.length_mm + driver.straight_mm
               - a.insertion_mm + travel)
        result["components"].append(_place(name, i, site, end))
        result["withdrawn_components"].append(_place(j.prefix+"Key", i, site, end))
    if margin > 0:
        result["status"] = "review_only"
    else:
        result["reason"] = "insufficient_independent_travel"
    return result


@screening_only
def plan_socket_trial(req: SocketTrial) -> dict:
    j, a = req.joint, req.access
    joint = plan_counterbore_joint(j)
    access = plan_socket_access(a)
    result = dict(status="hold", production_release=False, joint=joint, access=access, trial=None,
                  pending=["full_assembly_access", "native_interference", "head_fillet_and_chamfers",
                           "thread_fit", "load_and_torque", "supplier_dimensions"])
    if joint["selected"] is None or access["installed"] is None:
        return result
    screw = j.options[joint["selected"]]
    if _d(a.removal.overall_max_mm) < sum(map(_d, (screw.length_mm, screw.length_error_mm,
                                                    j.head_height_mm, j.recess_allowance_mm))):
        raise ValueError("removal envelope too short for selected screw")
    driver = a.drivers[access["installed"]]
    handle, = driver.tail
    sn, tn = j.prefix+"Screw", j.prefix+"Key"
    pocket = dict(feature="pocket", name="Hex", face="bottom", profile=_hexagon(a.socket_flats_min_mm),
                  depth=a.straight_end_mm)
    parts = [_solid(j, sn, j.head_diameter_mm, j.head_height_mm, _circle(j.major_mm), screw.length_mm, pocket),
             _solid(j, tn, handle.diameter_max_mm, handle.length_mm, _hexagon(driver.flats_max_mm),
                    driver.straight_mm)]
    components = []
    for i, site in enumerate(j.sites, 1):
        face = site.web_mm + j.head_height_mm
        tail = face + handle.length_mm + driver.straight_mm - a.insertion_mm
        components.extend((_place(sn, i, site, face), _place(tn, i, site, tail)))
    result.update(status="trial_only", withdrawal=_withdrawal(j, a, driver),
                  trial=dict(parts=parts, components=components, screw_code=screw.code,
                                                  driver_code=driver.code, shank="smooth_major_diameter"))
    return result


def compare_strokes(joint, tooling, joint_issues, *, preload=None):
    """Re-screen supplied strokes without replacing the requested assembly or releasing probes."""
    results = []
    for stroke in tooling.alternate_follow_mm:
        other = tooling.model_copy(update={"follow_mm": stroke, "alternate_follow_mm": []})
        screws, tools = screen_socket_pairs(joint, other, preload=preload)
        si = screws["selected"]
        di = tools["selected"] if tools else None
        issues = list(joint_issues)
        if si is None:
            issues.append("no_compatible_screw")
        elif di is None:
            issues.append("no_compatible_driver")
        row = dict(follow_mm=stroke, status="hold" if issues else "review_only", issues=issues,
                   screw_index=si, driver_index=di, production_release=False,
                   screw_failures=[item["failures"] for item in screws["options"]])
        if preload:
            row["preload_status"] = screws["preload"]["status"]
            row["process_index"] = screws["process_index"]
        if tools:
            row["drivers"] = []
            for driver in tools["drivers"]:
                hits = driver.get("neighbors", {}).get("candidates", [])
                row["drivers"].append(dict(code=driver["code"], failures=driver["installed"]["failures"],
                                           neighbor_hits=len(hits), first_hit=hits[0] if hits else None))
        results.append(row)
    return results


def screen_socket_pairs(joint: CounterboreJoint, tooling: CounterboreTooling, *,
                        preload: PreloadInputs | None = None):
    """Screen extraction before ranking. All sites share one passage and one screw family."""
    site = joint.sites[0]
    recess = _d(site.seat_depth_mm) - _d(joint.head_height_mm) + _d(joint.recess_allowance_mm)
    if recess <= 0:
        raise ValueError("expected a recessed head with a positive passage depth")
    inputs = tooling.model_dump(include=set(SocketInputs.model_fields))
    rows = plan_counterbore_joint(joint)["options"]
    choices = []
    for option, row in zip(joint.options, rows, strict=True):
        # Conservative independent upper bounds, consistent with SocketTrial.
        length = sum(map(_d, (option.length_mm, option.length_error_mm,
                             joint.head_height_mm, joint.recess_allowance_mm)))
        access = SocketAccess(
            **inputs, preassembly_excludes=[],
            layers=[dict(owner=site.plate, span_mm=[0, float(recess)], bore_min_mm=tooling.bore_min_mm,
                         offset_max_mm=tooling.offset_max_mm)],
            removal=dict(seat_layer=0, overall_max_mm=float(length), follow_mm=tooling.follow_mm,
                         head_diameter_max_mm=tooling.head_diameter_max_mm))
        trial = SocketTrial(joint=joint, access=access)
        choices.append(trial)
        margin = _d(tooling.follow_mm) - length - recess
        row["follow_margin_mm"] = float(margin)
        row["follow_above_mm"] = float(length + recess)
        upper = _d(option.length_mm) + margin
        window = row["length_window"]
        if window and upper <= _d(window["max_mm"]):
            window = (dict(window, max_mm=float(upper), max_inclusive=False)
                      if upper > _d(window["min_mm"]) else None)
        row["length_window_with_follow"] = window
        if margin <= 0:
            row["failures"].append("screw_not_clear")
        row["axial_budget_with_follow"] = None if row["failures"] else _axial_budget(joint, option, margin)
    ranked = rank_screws(joint, rows)
    if preload is not None:
        request = JointPreload(joint=joint, **preload.model_dump())
        review = screen_preload_options(request, rows)
        review.pop("geometry")
        process = review["selected"] if review["selected"] is not None else review["trial"]
        winner = None
        if process is not None:
            code = review["processes"][process]["screw_code"]
            winner = next(i for i, option in enumerate(joint.options) if option.code == code)
        ranked.update(geometry_only=False, geometry_selected=ranked["selected"], selected=winner,
                      status=review["status"], cost_compared=review["cost_compared"], trial=None,
                      preload=review, process_index=process)
    idx = ranked["selected"]
    if idx is None:
        return ranked, None
    # Access around the head and the fixed-screw withdrawal are common to all
    # remaining lengths. Check each driver, including the independent pull.
    trial = choices[idx]
    access = plan_socket_access(trial.access)
    for driver, row in zip(tooling.drivers, access["candidates"], strict=True):
        if driver.tail[0].diameter_max_mm < 2*driver.flats_max_mm/math.sqrt(3):
            row["installed"]["failures"].append("handle_smaller_than_hex_corners")
        if _d(tooling.withdrawal_mm) <= _d(tooling.insertion_mm) + _d(tooling.depth_error_mm) + recess:
            row["installed"]["failures"].append("insufficient_independent_travel")
        if tooling.neighbors is not None and not row["installed"]["failures"]:
            sweep = plan_socket_sweep(SocketSweep(
                sites=joint.sites, access=trial.access, driver_code=driver.code, prefix=joint.prefix,
                head_height_mm=joint.head_height_mm, face_error_mm=joint.recess_allowance_mm,
                offset_mm=tooling.offset_max_mm, neighbors=tooling.neighbors))
            row["neighbors"] = sweep["neighbors"]
            if row["neighbors"]["candidates"]:
                row["installed"]["failures"].append("neighbor_box")
            elif sweep["status"] != "review_only":
                row["installed"]["failures"].append("sweep_clearance")
        row["installed"]["feasible"] = not row["installed"]["failures"]
    driver_idx = min((i for i, row in enumerate(access["candidates"]) if row["installed"]["feasible"]),
                     key=lambda i: tooling.drivers[i].cost, default=None)
    report = dict(drivers=access["candidates"], selected=driver_idx, trial=None, production_release=False,
                  request=trial.access.model_dump(mode="json"))
    if driver_idx is not None:
        # Reuse the exact placement and sweep logic with the selected pair only.
        checked = plan_socket_trial(SocketTrial(
            joint=joint.model_copy(update={"options": [joint.options[idx]]}),
            access=trial.access.model_copy(update={"drivers": [tooling.drivers[driver_idx]]})))
        if not checked["trial"] or checked["withdrawal"]["status"] != "review_only":
            raise ValueError("selected pair failed its independent trial")
        report.update(trial=checked["trial"], withdrawal=checked["withdrawal"], pending=checked["pending"])
    return ranked, report
