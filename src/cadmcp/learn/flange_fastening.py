"""Measured socket samples, internal key probes and four-site external access."""
import base64
import gzip
from hashlib import sha256
from itertools import product
import math

from ..ir import PartSpec
from ..ir.assembly import MountingSite
from ..ir.resolve import resolve_part
from .captive_joint import _body, _shift
from .key_export import _extrude, _hex
from .socket_cap import measure_socket_cap
from .step_pair import _bounds, _common, _mounted, _read


def read_sample(raw):
    body, _, source = _body(raw)
    measured = measure_socket_cap(body)
    return _mounted(body, measured["frame"]), dict(source, **measured)


def mounting_sites(design):
    p = design["trial"]["part"]["parameters"]
    board = design["joint"]["plate"]
    return [MountingSite(tap="Plate", plate="Flange", entry_mm=(x, y, p["Height"]), inward=(0., 0., 1.),
                         drill_diameter_mm=board["holes"][0]["diameter_mm"],
                         drill_depth_mm=board["thickness_mm"], clearance_diameter_mm=p["Pilot"],
                         web_mm=round(p["Height"]-p["HeadDepth"], 8),
                         seat_diameter_mm=p["Head"], seat_depth_mm=p["HeadDepth"])
            for x, y in product((-p["PitchX"]/2, p["PitchX"]/2), (-p["PitchY"]/2, p["PitchY"]/2))]


def _gauge(key, m, *, shifted):
    # The measured angle is the normal of a flat, not the direction of a corner.
    normal = m["hex_normal_rad"]
    a = normal + math.pi/6
    offset, width = 0., key.flats_mm
    if shifted:
        a -= math.radians(key.tolerance.clock_error_deg)
        offset, width = key.radial_loss_mm, key.largest_flats_mm
    direction = (0., 0., 1.)
    top = -m["head_height_mm"]
    center = (offset*math.cos(normal), offset*math.sin(normal), top-1)
    face = _hex(center, direction, (math.cos(a), math.sin(a), 0.), width/math.sqrt(3))
    return _extrude(face, direction, key.insertion_mm+1)


def export_drive(key, body, measured, code, check):
    from .bench_export import _roundtrip
    from .key_export import _one

    pair, raw = _roundtrip(dict(Screw=body, Gauge=_one(_gauge(key, measured, shifted=True))))
    volume = _common(pair["Screw"], pair["Gauge"])
    if not math.isclose(volume, check["shifted_overlap_mm3"], rel_tol=1e-6, abs_tol=1e-6):
        raise ValueError("changed gauge intersection on STEP readback")
    return dict(code=code, solids=len(pair), readback_overlap_mm3=volume,
                scope="nominal_socket_max_tool_lateral_and_clock_error", sha256=sha256(raw).hexdigest(),
                step_gzip_base64=base64.b64encode(gzip.compress(raw, mtime=0)).decode())


def socket_check(key, body, m):
    from ..socket_drive import drive_window

    gauge = _gauge(key, m, shifted=False)
    volume = _common(body, gauge)
    clearance = (m["socket_flats_mm"]-key.flats_mm)/2-key.radial_loss_mm-m["trim_error_mm"]
    loose = (m["socket_flats_mm"]-key.flats_mm)/2+key.radial_loss_mm+m["trim_error_mm"]
    straight = max(0., min(m["straight_end_mm"], key.insertion_mm)-m["straight_start_mm"])
    issues = []
    extra = {}
    if key.tolerance:
        bounds = drive_window(key, m)
        clearance, loose = bounds["radial_margin_mm"], bounds["side_gap_max_mm"]
        shifted = _common(body, _gauge(key, m, shifted=True))
        extra.update(window=bounds, shifted_overlap_mm3=shifted)
        if shifted:
            issues.append("shifted_key_interference")
    if clearance <= 0:
        issues.append("key_flats")
    if loose > key.max_side_gap_mm:
        issues.append("key_loose")
    if volume:
        issues.append("key_solid_interference")
    if key.insertion_mm > m["straight_end_mm"] or straight < key.minimum_straight_mm:
        issues.append("key_depth")
    return dict(issues=issues, overlap_mm3=volume, straight_mm=straight, radial_margin_mm=clearance,
                side_gap_max_mm=loose, **extra)


def _sweep(x, y, z, radius, start):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, start), gp_Dir(0, 0, 1)), radius, z-start).Shape()


def _intersections(probe, objects):
    lo, hi = _bounds(probe)
    hits = {}
    for k, shape in objects.items():
        low, high = _bounds(shape)
        if any(a > b or c < d for a, b, c, d in zip(lo, high, hi, low)):
            continue
        if volume := _common(probe, shape):
            hits[k] = volume
    return hits


def _offset_samples(pin, site, joint, demand, key, top):
    """Keep nominal holder collisions separate from conservative clearance failures."""
    x, y = site.entry_mm[:2]
    scale = demand/math.hypot(x, y)
    travel = joint["axial_play_mm"]
    end = top-key.exposed_mm
    start = min(_bounds(pin)[0][2]-travel-1., end-key.holder_length_mm)
    sweep = _sweep(x, y, end, key.holder_diameter_mm/2, start)
    offsets = [(0., 0., travel/2)] + [(x*scale, y*scale, t) for t in (0., travel/2, travel)]
    checks = []
    for dx, dy, drop in dict.fromkeys(offsets):
        placed = _shift(pin, dx, dy, drop)
        hits = _intersections(sweep, {"Insert": placed})
        checks.append(dict(offset_mm=[dx, dy, -drop], holder_sweep_mm3=hits.get("Insert", 0.)))
    return checks


def assembly_diagnostic(q, design, sites, plate, insert, body, measured, built):
    from ..flange_fastening import floating_clearance
    from .bench_export import _roundtrip
    from .stepped_flange import replay

    joint = design["joint"]
    board = _mounted(_body(plate)[0], joint["plate"]["frame_mm"])
    pin = _mounted(_body(insert)[0], joint["insert"]["frame_mm"])
    cap = _shift(pin, 0., 0., joint["axial_play_mm"]/2)
    flange = _read(built) if built else replay(resolve_part(PartSpec(**design["trial"]["part"])))
    base = dict(Plate=board, Insert=cap, Flange=flange)
    screws = {f"Screw{i}": _shift(body, *s.entry_mm[:2], -s.seat_depth_mm)
              for i, s in enumerate(sites, 1)}
    checks, issues = [], []
    key = q.key
    for (name, bolt), site in zip(screws.items(), sites, strict=True):
        x, y, level = site.entry_mm
        top = site.seat_depth_mm-measured["head_height_mm"]
        others = {k: v for k, v in screws.items() if k != name}
        unwanted = _intersections(bolt, dict(others, Flange=flange, Insert=cap))
        # Smooth major diameter intentionally intersects the smaller tap drill.
        # Measure this separately; a positive intersection is not a verified thread.
        pilot = _common(bolt, board)
        if unwanted or not pilot:
            issues.append("installed_geometry_"+name)
        extra = q.radial_allowance_mm+key.radial_loss_mm
        end = top+q.recess_allowance_mm
        holder_end = end-key.exposed_mm
        start = min(_bounds(cap)[0][2]-1., holder_end-key.holder_length_mm)
        bit = _sweep(x, y, end+key.insertion_mm, key.largest_flats_mm/math.sqrt(3)+extra, start)
        holder = _sweep(x, y, holder_end, key.holder_diameter_mm/2+extra, start)
        obstacles = dict(base, **others)
        bit_hits = _intersections(bit, obstacles)
        holder_hits = _intersections(holder, obstacles)
        if bit_hits or holder_hits:
            issues.append("driver_path_"+name)
        floating = floating_clearance(q, design, site, top)
        samples = _offset_samples(pin, site, joint, q.design.joint.radial_demand_mm, key, top)
        if floating["issues"]:
            issues.append("floating_envelope_"+name)
        if any(s["holder_sweep_mm3"] for s in samples):
            issues.append("nominal_holder_sweep_"+name)
        checks.append(dict(site=name, position_mm=[x, y, level], unintended_mm3=unwanted,
                           floating=floating, nominal_samples=samples,
                           smooth_pilot_overlap_mm3=pilot, bit_hits_mm3=bit_hits, holder_hits_mm3=holder_hits))
    result = dict(code=q.inspect_code, sites=checks, issues=issues, scope="straight_approach_with_parallel_float",
                  step_pose="centered_mid_travel", motion_authorized=False,
                  thread_verified=False, production_release=False)
    if q.design.export_step:
        actual, raw = _roundtrip(dict(base, **screws))
        for item in checks:
            name = item["site"]
            volume = _common(actual[name], actual["Plate"])
            if not math.isclose(volume, item["smooth_pilot_overlap_mm3"], rel_tol=1e-6, abs_tol=1e-5):
                raise ValueError("changed screw to pilot intersection on readback")
            other = {k: v for k, v in actual.items() if k not in ("Plate", name)}
            hits = _intersections(actual[name], other)
            if hits.keys() != item["unintended_mm3"].keys():
                raise ValueError("changed screw contact on readback")
        result.update(sha256=sha256(raw).hexdigest(), solids=len(actual),
                      step_gzip_base64=base64.b64encode(gzip.compress(raw, mtime=0)).decode())
    return result
