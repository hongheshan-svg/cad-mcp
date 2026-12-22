"""Reverse-size the thin section from all swept finger positions and registered obstacles."""
from hashlib import sha256
import math

from ..finger_search import compare, dimensions, limits, pin_loading
from ..jaw_finger import compile_finger, finger_spec
from .bench_export import _roundtrip
from .jaw_finger import export_finger
from .paired_span import _distance_bound
from .pin_transfer import _route
from .slot_bridge import _box
from .step_change import _difference
from .step_pair import _bounds, _common, _mounted, _overlap, _read, _volume_center


def _threshold(models, bounds, y, route, tool, search, stock):
    """Find the last obstacle along the root. The thin tip has its own full sweep check."""
    direction = route["from_y"]
    delta = stock.root_mm+search.size_tolerance_mm-tool.jaw_thickness_mm
    margin = tool.margin_mm
    requirement = 0.
    blocker = None
    for stage in route["phases"]:
        name = stage["phase"]
        if name.startswith("blade_"):
            continue
        lo, hi = [list(p) for p in stage["bounds_mm"]]
        if name.startswith("upper_"):
            hi[2] += delta
        else:
            lo[2] -= delta
        if direction > 0:
            lo[1] = y-margin
            hi[1] += search.mount_mm
        else:
            hi[1] = y+margin
            lo[1] -= search.mount_mm
        # For a step at distance t the swept root is the same box truncated
        # at t on the near side. One Boolean gives the bound for every t.
        extended = _box(*(v for pair in zip(lo, hi) for v in pair))
        for key, extent in bounds.items():
            if _distance_bound((lo, hi), extent) > 1e-5:
                continue
            volume, overlap = _overlap(extended, models[key])
            if volume <= 0:
                continue
            last = max(direction*(p[1]-y) for p in _bounds(overlap))
            needed = last+search.station_tolerance_mm+margin
            if needed > requirement:
                requirement = needed
                blocker = dict(member=key, phase=name, obstacle_end_mm=last)
    return dict(root_mm=stock.root_mm, transition_above_mm=requirement, limiting=blocker,
                side=route["side"], from_y=direction)


def evaluate(search, tool, case, access, models):
    limits(search, tool)
    # The trailing edge is the width datum. Check the largest section, then
    # size the cantilever with the thinnest permitted material.
    t = search.size_tolerance_mm
    expanded = tool.model_copy(update=dict(jaw_thickness_mm=tool.jaw_thickness_mm+t,
                                            jaw_width_mm=tool.jaw_width_mm+t, margin_mm=tool.margin_mm+2e-5))
    bounds = {k: _bounds(v) for k, v in models.items() if k != "axle"}
    y = access["axis_yz_mm"][0]
    corridors, rejected = [], []
    for path in access["paths"]:
        for entry in path.get("transverse", []):
            if path["pin_blocked"] or not entry["envelope_clear"]:
                continue
            route = _route(models, bounds, access, path, entry, expanded)
            if not route["geometry_clear"]:
                rejected.append({k: route[k] for k in ("side", "from_y", "issues")})
                continue
            for stock in search.stocks:
                corridors.append(_threshold(models, bounds, y, route, expanded, search, stock))
    loading = None
    if search.transport:
        volume, center = _volume_center(models["axle"])
        if math.dist(center[1:], access["axis_yz_mm"]) > 1e-5:
            raise ValueError("off-axis pin needs a separate torque model")
        ends = [p[0] for p in _bounds(models["axle"])]
        loading = pin_loading(search, tool, volume, center[0], ends, access["diameter_mm"])
    report = compare(search, tool, case, corridors, loading)
    report["rejected_approaches"] = rejected
    return report


def _handoff(models, access, route, tool, data, emit):
    side, approach = route["side"], route["from_y"]
    y, z = access["axis_yz_mm"]
    gap = access["diameter_mm"]/2
    dx = route["handoff_dx_mm"]
    pin = _mounted(models["axle"], [[1., 0., 0., dx], [0., 1., 0., 0.], [0., 0., 1., 0.]], copy=False)
    center = sum(route["grip_x_mm"])/2
    blade = route["blade_contact_x_mm"]
    pad = tool.pad_radius_mm
    bodies = dict(anchor=models["anchor"], axle=pin,
                  blade=_box(*sorted((blade, blade+side*tool.blade_thickness_mm)),
                             *sorted((y-approach*pad, y+approach*tool.reach_mm)), z-pad, z+pad))
    frames = {}
    for key, sense in (("upper", 1.), ("lower", -1.)):
        frame = [[0., -approach*sense, 0., center], [float(approach), 0., 0., y],
                 [0., 0., sense, z+gap*sense]]
        bodies[key] = _mounted(_read(data), frame, copy=False)
        frames[key] = frame
    saved, raw = _roundtrip(bodies)
    for key, body in bodies.items():
        if not _difference(body, saved[key])["same_solid"]:
            raise ValueError("handoff changed after reopening")
    for key in frames:
        for other in ("anchor", "axle", "blade"):
            if _common(saved[key], saved[other]):
                raise ValueError("finger overlaps handoff solids")
    emit("finger-handoff.step", raw)
    return dict(file="finger-handoff.step", sha256=sha256(raw).hexdigest(), local_only=True, readback=True,
                frames=frames, bounds_mm={k: _bounds(v) for k, v in saved.items()})


def _entry_geometry(spec, models, access):
    from .pin_transfer import _bearing
    from .step_access import _cylinder
    from .step_change import _cut_shape, _cut_solids

    if "link_rod" not in models:
        raise ValueError("missing registered rod eye")
    args = (access["axis_yz_mm"], access["diameter_mm"])
    ears = _bearing(models["anchor"], *args, True, 1)
    eye = _bearing(models["link_rod"], *args, True, 1)
    lands = _bearing(models["axle"], *args, False, 1)
    if (len(ears) != 2 or len(eye) != 1 or ears[0][1] > eye[0][0]+1e-5 or eye[0][1] > ears[1][0]+1e-5
            or not any(a <= ears[0][1]+1e-5 and b >= ears[1][0]-1e-5 for a, b in lands)):
        raise ValueError("expected separate coaxial ear, eye and ear with a continuous pin land")
    # A semicircular slot end has exactly the same axis and diameter as
    # a bore. Require a continuous thin annulus over the measured land.
    for key, spans in (("anchor", ears), ("link_rod", eye)):
        for a, b in spans:
            axis = (1., 0., 0.)
            origin = (0., *args[0])
            radius = args[1]/2
            if b-a <= 2e-5:
                raise ValueError("unresolved pin bearing length")
            shell = _cut_shape(_cylinder(origin, axis, radius+.001, a+1e-5, b-1e-5),
                               _cylinder(origin, axis, radius, a-1., b+1.))
            if _cut_solids(shell, models[key]):
                raise ValueError("slotted or interrupted pin bore")
    if spec.pin_entry.length_upper_mm < access["length_mm"]-1e-6:
        raise ValueError("entry length does not cover registered pin")
    if abs(spec.source.axle_bore_mm-access["diameter_mm"]) > 1e-5:
        raise ValueError("registered nominal pin envelope does not match the bore")
    return dict(ear_spans_mm=ears, eye_span_mm=eye[0], pin_lands_mm=lands, pin_length_mm=access["length_mm"],
                axis_yz_mm=args[0], nominal_diameter_mm=args[1])


def _entry_gauge(report, emit):
    """Reopen independent limit gauges. Their 1 mm walls are visualization only."""
    from .channel_export import _solid
    from .step_access import _cylinder
    from .step_change import _cut_shape
    from .translation import _gap

    study = report["entry"]
    index = str(report["eligible"][0])
    name = study["accepted"][index][0]
    case = study["rows"][index][name]
    layout = study["geometry"]
    y, z = layout["axis_yz_mm"]
    axis = (1., 0., 0.)
    near, far = layout["ear_spans_mm"]
    bodies = {}
    for bore, (a, b) in zip(case["bores"], [near, layout["eye_span_mm"], far], strict=True):
        dy, dz = bore["offset_yz_mm"]
        point = (0., y+dy, z+dz)
        r = bore["usable_radius_mm"]
        bodies[bore["member"]] = _solid(_cut_shape(_cylinder(point, axis, r+1, a, b),
                                                  _cylinder(point, axis, r, a-1, b+1)))
    dy, dz = case["target_yz_mm"]
    radius = max(case["feed_radius_mm"], case["push_radius_mm"])
    bodies["sweep"] = _cylinder((0., y+dy, z+dz), axis, radius, near[0]-1, far[1]+1)
    saved, raw = _roundtrip(bodies)
    if not all(_difference(body, saved[key])["same_solid"] for key, body in bodies.items()):
        raise ValueError("changed entry gauge on STEP readback")
    gaps = {}
    for bore in case["bores"]:
        key = bore["member"]
        gap = _gap(saved[key], saved["sweep"])
        expected = min(bore["feed_reserve_mm"], bore["push_reserve_mm"])
        if not gap > 0 or abs(gap-expected) > 1e-6 or _common(saved[key], saved["sweep"]):
            raise ValueError("entry gauge clearance differs from the analytic bound")
        gaps[key] = gap
    emit("entry-gauge.step", raw)
    study["gauge"] = dict(file="entry-gauge.step", sha256=sha256(raw).hexdigest(), readback=True,
                          row=int(index), drive=name, gaps_mm=gaps, scope="radial_limit_gauges_only",
                          bounds_mm={key: _bounds(v) for key, v in saved.items()})


def select(spec, models, access, emit, *, lead=None):
    search = spec.finger_search
    tool, = [t for t in spec.tools if t.name == search.tool]
    report = evaluate(search, tool, spec.grip_case, access, models)
    if not report["eligible"]:
        report["issues"] = ["no_screened_finger"]
        return report
    if getattr(spec, "pin_drive", None):
        from ..pin_drive import screen

        screen(report, spec, tool, access["diameter_mm"])
        if not report["eligible"]:
            report["issues"] = ["no_screened_pin_drive"]
            return report
    if getattr(spec, "pin_entry", None):
        from ..pin_entry import screen_entry

        screen_entry(spec, tool, report, _entry_geometry(spec, models, access))
        if not report["eligible"]:
            report["issues"] = ["no_screened_pin_entry"]
            return report
        if lead and spec.pin_lead.stop:
            from .pin_transition import screen_transition

            screen_transition(spec, models, access, tool, report, lead)
            if not report["eligible"]:
                report["issues"] = ["no_screened_pin_transition"]
                return report
        _entry_gauge(report, emit)
    row = report["rows"][report["eligible"][0]]
    stock, = [s for s in search.stocks if s.root_mm == row["root_mm"]]
    dims = dimensions(search, tool, stock, row["transition_mm"])
    part = finger_spec(part_no=search.number, material=search.material,
                       material_density_kg_m3=search.material_density_kg_m3, **dims)
    native = compile_finger(part)
    data, proof = export_finger(**dims)
    if not proof["same_solid"] or not math.isclose(
            proof["volume_mm3"], row["per_blank_mm3"]-row["removal_mm3"], abs_tol=1e-5, rel_tol=1e-9):
        raise ValueError("finger stock does not balance")
    path = max((report["corridors"][i] for i in row["routes"]), key=lambda p: (p["from_y"], p["side"]))
    if report.get("transition"):
        path = report["corridors"][report["transition"]["selected_route"]]
    entry_path, = [p for p in access["paths"] if p["side"] == path["side"]]
    entry, = [v for v in entry_path["transverse"] if v["from_side_y"] == path["from_y"]]
    bounds = {k: _bounds(v) for k, v in models.items() if k != "axle"}
    route = _route(models, bounds, access, entry_path, entry, tool)
    if not route["geometry_clear"]:
        raise ValueError("nominal finger approach differs from screened approach")
    emit("finger.step", data)
    report.update(dimensions=dims, file="finger.step", proof=proof, native=native, issues=[],
                  handoff=_handoff(models, access, route, tool, data, emit), illustrated=path)
    return report
