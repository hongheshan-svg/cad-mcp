"""Read simplified external hex fasteners from analytic STEP solids, independently of their names."""
import hashlib
import math

from .step_pair import _bounds, _cross, _mounted, _overlap, _read, _volume

_EPS = 1e-5  # numerical tolerance only, in mm


def _dot(x, y):
    return sum(a*b for a, b in zip(x, y, strict=True))


def _sub(x, y):
    return [a-b for a, b in zip(x, y, strict=True)]


def _walk(shape, kind):
    from OCP.TopExp import TopExp_Explorer

    explorer = TopExp_Explorer(shape, kind)
    while explorer.More():
        yield explorer.Current()
        explorer.Next()


def _annulus(face):
    """One plane, two full concentric boundaries. A circular arc alone is insufficient."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopoDS import TopoDS

    circles = []
    for edge in _walk(face, TopAbs_EDGE):
        curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
        if curve.GetType() != GeomAbs_Circle:
            return None
        circle = curve.Circle()
        circles.append((circle.Radius(), circle.Location().Coord(), curve.LastParameter()-curve.FirstParameter()))
    if not circles:
        return None
    outer, center, _ = max(circles)
    inner = min(circles)[0]
    if outer-inner <= _EPS or any(math.dist(p, center) > _EPS for _, p, _ in circles):
        return None
    for radius in (inner, outer):
        if abs(sum(angle for r, _, angle in circles if abs(r-radius) < _EPS)-math.tau) > 1e-6:
            return None
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(face, props)
    if not math.isclose(props.Mass(), math.pi*(outer**2-inner**2), rel_tol=1e-7):
        return None
    return dict(center_mm=center, outer_mm=2*outer, inner_mm=2*inner)


def _hex_land(face):
    """Recognize the inscribed annulus of a regular hexagon with one centred bore."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_WIRE
    from OCP.TopoDS import TopoDS

    if sum(1 for _ in _walk(face, TopAbs_WIRE)) != 2:
        return None
    segments, arcs = [], []
    for edge in _walk(face, TopAbs_EDGE):
        curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
        a, b = curve.FirstParameter(), curve.LastParameter()
        if curve.GetType() == GeomAbs_Line:
            segments.append((curve.Value(a).Coord(), curve.Value(b).Coord()))
        elif curve.GetType() == GeomAbs_Circle:
            circle = curve.Circle()
            arcs.append((circle.Location().Coord(), circle.Radius(), b-a))
        else:
            return None
    if len(segments) != 6 or not arcs or abs(sum(a for _, _, a in arcs)-math.tau) > 1e-6:
        return None
    center, inner, _ = arcs[0]
    if any(abs(r-inner) > _EPS or math.dist(c, center) > _EPS for c, r, _ in arcs):
        return None
    side = math.dist(*segments[0])
    flat = math.sqrt(3)*side/2
    if flat <= inner+_EPS or any(abs(math.dist(a, b)-side) > _EPS
                                 or any(abs(math.dist(p, center)-side) > _EPS for p in (a, b))
                                 for a, b in segments):
        return None
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(face, props)
    if not math.isclose(props.Mass(), 3*side*flat-math.pi*inner**2, rel_tol=1e-7):
        return None
    return dict(center_mm=center, inner_mm=2*inner, outer_mm=2*flat, boundary="inscribed_hexagon")


def measure_flat_washer(data):
    """Accept only a straight annulus with two complete, coaxial, flat lands."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS

    solid = _read(data)
    ends, walls = [], []
    for face in _walk(solid, TopAbs_FACE):
        surf = BRepAdaptor_Surface(TopoDS.Face(face))
        if surf.GetType() == GeomAbs_Plane and (ring := _annulus(face)):
            ends.append(ring)
        elif surf.GetType() == GeomAbs_Cylinder:
            walls.append(surf.Cylinder())
        else:
            raise ValueError("expected an unbroken flat washer without bevels or recesses")
    if len(ends) != 2:
        raise ValueError("expected two flat washer lands")
    a, b = ends
    vector = _sub(b["center_mm"], a["center_mm"])
    height = math.hypot(*vector)
    inner, outer = a["inner_mm"], a["outer_mm"]
    if (height <= _EPS or abs(inner-b["inner_mm"]) > _EPS or abs(outer-b["outer_mm"]) > _EPS):
        raise ValueError("washer end sizes differ")
    axis = [v/height for v in vector]
    for wall in walls:
        diameter = 2*wall.Radius()
        offset = _sub(wall.Location().Coord(), a["center_mm"])
        if (min(abs(diameter-inner), abs(diameter-outer)) > _EPS
                or math.hypot(*_cross(axis, offset)) > _EPS
                or math.hypot(*_cross(axis, wall.Axis().Direction().Coord())) > 1e-7):
            raise ValueError("washer wall not concentric with both lands")
    volume = math.pi*(outer**2-inner**2)*height/4
    if not walls or not math.isclose(_volume(solid), volume, rel_tol=1e-7):
        raise ValueError("incomplete washer volume")
    return dict(sha256=hashlib.sha256(data).hexdigest(), inner_mm=inner, outer_mm=outer,
                height_mm=height, center_mm=a["center_mm"], axis=axis, volume_mm3=volume)


def _full_flats(faces, flats, center, axis, low, high, half):
    """Find common axial bands clear of every trim inside the nominal flats."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepClass import BRepClass_FaceClassifier
    from OCP.GeomAbs import GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_IN
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Pnt

    if half <= _EPS:
        raise ValueError("degenerate flat width")
    blocked, planes = [], []
    for face, (normal, distance) in zip(faces, flats, strict=True):
        frame = (normal, _cross(axis, normal), axis)
        local = TopoDS.Face(_mounted(face, [[*v, -_dot(center, v)] for v in frame]))
        planes.append((local, distance))
        for raw in _walk(local, TopAbs_EDGE):
            edge = TopoDS.Edge(raw)
            curve = BRepAdaptor_Curve(edge)
            a, b = _bounds(edge)
            # Only ignore a straight side lying outside the open strip. A hole, even
            # far from the centre line, splits the band. Never sum disjoint strips.
            if curve.GetType() == GeomAbs_Line:
                ends = [curve.Value(t).Y() for t in (curve.FirstParameter(), curve.LastParameter())]
                if min(ends) >= half-_EPS or max(ends) <= -half+_EPS:
                    continue
            pad = max(_EPS, BRep_Tool.Tolerance_s(edge), BRep_Tool.Tolerance_s(local))
            blocked.append((a[2]-pad, b[2]+pad))
            if len(blocked) > 1024:
                raise ValueError("too many flat trims")
    bands = []
    cursor = low
    for start, stop in sorted(blocked)+[(high, high)]:
        if cursor >= high:
            break
        end = min(start, high)
        if end-cursor > _EPS:
            z = (cursor+end)/2
            # With no boundary crossing this connected strip, one interior witness
            # per face distinguishes metal from the exterior or an internal cutout.
            if all(BRepClass_FaceClassifier(f, gp_Pnt(d, 0, z), _EPS).State() == TopAbs_IN
                   for f, d in planes):
                bands.append([cursor, end])
        cursor = max(cursor, stop)
    return dict(origin_mm=center, axis=axis, width_mm=2*(half-_EPS), bands_mm=bands,
                longest_mm=max((b-a for a, b in bands), default=0.), tool_fit_verified=False)


def _features(body, *, opposed=False):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Plane, GeomAbs_Torus
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    planes, lands, walls = [], [], []
    for raw in _walk(body, TopAbs_FACE):
        if len(planes)+len(walls) >= 160:
            raise ValueError("too many faces for a simplified fastener")
        face = TopoDS.Face(raw)
        s = BRepAdaptor_Surface(face)
        kind = s.GetType()
        reverse = face.Orientation() == TopAbs_REVERSED
        if kind == GeomAbs_Plane:
            plane = s.Plane()
            normal = [(-1 if reverse else 1)*x for x in plane.Axis().Direction().Coord()]
            planes.append((plane.Location().Coord(), normal, face))
            if land := _annulus(face):
                lands.append(dict(land, outward=normal))
        elif kind in (GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Torus):
            obj = {GeomAbs_Cylinder: s.Cylinder, GeomAbs_Cone: s.Cone, GeomAbs_Torus: s.Torus}[kind]()
            walls.append((obj.Axis(), obj.Radius() if kind == GeomAbs_Cylinder else None, reverse))
        else:
            raise ValueError("expected analytic surfaces without modelled threads")
    if not lands and not opposed and not any(reverse and r for _, r, reverse in walls):
        # A circular cap on top of a hex also leaves a hexagonal annulus.
        # Only the plane touching the projecting cylindrical stem is a seat.
        diameters = [2*r for _, r, reverse in walls if r is not None and not reverse]
        for _, normal, face in planes:
            if (land := _hex_land(face)) and any(abs(land["inner_mm"]-d) <= _EPS for d in diameters):
                lands.append(dict(land, outward=normal))
    if not lands:
        raise ValueError("no complete annular seat")
    center, axis = lands[0]["center_mm"], lands[0]["outward"]
    for land in lands:
        delta = _sub(land["center_mm"], center)
        land["offset_mm"] = _dot(delta, axis)
        if math.hypot(*_cross(delta, axis)) > _EPS or math.hypot(*_cross(land["outward"], axis)) > 1e-7:
            raise ValueError("misaligned seats")
    flats, faces = [], []
    for origin, normal, face in planes:
        if math.hypot(*_cross(normal, axis)) < 1e-7:
            continue
        if abs(_dot(normal, axis)) > 1e-7:
            raise ValueError("oblique flat")
        flats.append((normal, _dot(_sub(origin, center), normal)))
        faces.append(face)
    if opposed and len(flats) != 2:
        raise ValueError("expected two external wrench flats")
    if not opposed and len(flats) != 6:
        raise ValueError(f"expected six external wrench flats, observed {len(flats)}")
    x, radius = flats[0]
    y = _cross(axis, x)
    angles = sorted(math.atan2(_dot(n, y), _dot(n, x)) for n, _ in flats)
    if (radius <= 0 or any(abs(d-radius) > _EPS for _, d in flats)
            or any(abs(b-a-math.tau/len(flats)) > 1e-6 for a, b in zip(angles, angles[1:]))):
        raise ValueError("expected centered regular external flats")
    inner, outer = [], []
    for wall, r, reverse in walls:
        if (math.hypot(*_cross(wall.Direction().Coord(), axis)) > 1e-7
                or math.hypot(*_cross(_sub(wall.Location().Coord(), center), axis)) > _EPS):
            raise ValueError("off-axis surface")
        if r is not None:
            (inner if reverse else outer).append(2*r)
    transform = [[*v, -_dot(center, v)] for v in (x, y, axis)]
    spans = [_bounds(_mounted(face, transform)) for face in faces]
    # Axial projections can exclude short flats but do not establish full-width engagement.
    low = max(a[2] for a, b in spans)
    high = min(b[2] for a, b in spans)
    common = high-low
    if common <= _EPS:
        raise ValueError("no shared wrench span")
    for land in lands:
        if _dot(land["outward"], axis) > 0:
            setback = land["offset_mm"]-max(b[2] for a, b in spans)
        else:
            setback = min(a[2] for a, b in spans)-land["offset_mm"]
        land["flat_setback_mm"] = max(setback, 0.)
    half = min(d for _, d in flats)/math.sqrt(3)
    if opposed:
        if not inner or not outer or max(outer)-min(outer) > _EPS or min(outer) <= 2*radius:
            raise ValueError("expected bored round stock extending beyond the flats")
        half = math.sqrt((min(outer)/2)**2-radius**2)
    bands = _full_flats(faces, flats, center, axis, low, high, half)
    return _mounted(body, transform), lands, 2*radius, inner, outer, common, bands


def measure_opposed(data):
    """A two-flat body may have a different axial datum from the hex catalog."""
    local, _, drive, _, outer, span, bands = _features(_read(data), opposed=True)
    low, high = _bounds(local)
    return dict(sha256=hashlib.sha256(data).hexdigest(), across_mm=drive, stock_mm=max(outer),
                axial_bounds_mm=[low[2], high[2]], flat_bands=bands, wrench_span_upper_mm=span,
                production_release=False, thread_verified=False, tool_fit_verified=False)

def _cylinder(lo, hi, diameter):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, lo), gp_Dir(0, 0, 1)), diameter/2, hi-lo).Shape()


def measure_fastener(data):
    """Measure flat lands. Do not infer specification, thread series or strength from this geometry."""
    local, lands, drive, inner, outer, span, bands = _features(_read(data))
    low, high = _bounds(local)
    lo, hi = low[2], high[2]
    volume = _volume(local)
    if not 0 < volume or not _EPS < hi-lo < 10000:
        raise ValueError("invalid fastener size")
    # Use a circumscribed hex even when the corners are rounded. Reject unaccounted protrusions.
    round_extent = max([*outer, *(land["outer_mm"] for land in lands)])
    envelope = max(2*drive/math.sqrt(3), round_extent)
    cover = _cylinder(lo-1, hi+1, envelope+2*_EPS)
    if not math.isclose(_overlap(cover, local)[0], volume, rel_tol=1e-7):
        raise ValueError("unresolved radial protrusion")
    result = dict(sha256=hashlib.sha256(data).hexdigest(), drive_mm=drive, envelope_mm=envelope,
                  lands=lands, round_extent_mm=round_extent, wrench_span_upper_mm=span,
                  flat_bands=bands, thread_verified=False, load_verified=False, production_release=False,
                  purchase_authorized=False)
    if inner:
        bore = min(inner)
        if (len(lands) != 2 or abs(min(a["offset_mm"] for a in lands)-lo) > _EPS
                or abs(max(a["offset_mm"] for a in lands)-hi) > _EPS
                or _dot(lands[0]["outward"], lands[1]["outward"]) > -0.999999
                or bore <= 2*_EPS or bore >= drive
                or _overlap(local, _cylinder(lo-1, hi+1, bore-2*_EPS))[0] > 1e-7):
            raise ValueError("expected two end lands and a continuous coaxial bore")
        result.update(role="nut", height_mm=hi-lo, bore_mm=bore)
    else:
        if (len(lands) != 1 or not outer or lo >= -_EPS or hi <= _EPS
                or lands[0]["inner_mm"] >= drive):
            raise ValueError("expected a single under-head land with a projecting shank")
        shank = min(outer)
        # Limit support to simple smooth shanks. A root extending past this envelope needs a separate check.
        if abs(shank-lands[0]["inner_mm"]) > _EPS:
            raise ValueError("unsupported under-head transition")
        # Compare the same axial slice before and after applying the shank
        # limit. Reintegrating the trimmed head separately can introduce a
        # spurious volume delta at the conical ends of the six flats.
        stem_full = _overlap(local, _cylinder(_EPS, hi+1, envelope+2*_EPS))[0]
        stem = _overlap(local, _cylinder(_EPS, hi+1, shank+2*_EPS))[0]
        core = _cylinder(lo-1, hi+1, shank/4)
        if (stem <= 0 or not math.isclose(stem_full, stem, rel_tol=1e-7)
                or not math.isclose(_overlap(local, core)[0], math.pi*(shank/8)**2*(hi-lo),
                                    rel_tol=1e-6)):
            raise ValueError("unsupported stem or internal cavity")
        result.update(role="bolt", height_mm=-lo, length_mm=hi, shank_mm=shank)
    return result


def _seat_pose(land, target, top):
    # Outward normal at the contact face points towards the plates. Clocking is a trial only.
    z = [(-1 if top else 1)*v for v in land["outward"]]
    seed = min(range(3), key=lambda i: abs(z[i]))
    transverse = _cross([float(i == seed) for i in range(3)], z)
    x = [v/math.hypot(*transverse) for v in transverse]
    return [[*row, t-_dot(row, land["center_mm"])] for row, t in zip((x, _cross(z, x), z), target, strict=True)]


def fit_samples(result, plates, thickness, load_step):
    """Mount the selected samples at the same sites as the gauges, without replacing the native gauges."""
    from itertools import combinations

    from ..ir.assembly_resolve import matmul, rotate_xyz, translate

    catalog = result["catalog"]
    offer = catalog["offers"][result["selected"]]
    samples = {}
    for role in ("bolt", "nut"):
        record = catalog["records"][offer[role]]
        if model := record.get("step"):
            data = load_step(offer[role])
            if hashlib.sha256(data).hexdigest() != model["sha256"]:
                raise ValueError("fastener STEP changed before mounting")
            centers = offer["step_seats"][role]["centers_mm"]
            land = max((a for a in model["lands"] if a["center_mm"] in centers), key=lambda a: a["inner_mm"])
            samples[role] = (_read(data), land, model)
    mounted, poses, boxes, roles = {}, {}, {}, {}
    components = result["trial"]["assembly"]["components"]
    stack = result["pair"]["source_depth_mm"] + thickness
    for part in components:
        key, place = part["id"], part["place"]
        if key in ("Source", "Mate"):
            role = "ring" if key == "Source" else "plate"
            body = plates[role]
            pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))[:3]
        else:
            role = "bolt" if key.startswith("Bolt") else "nut"
            if role not in samples:
                continue
            body, land, _ = samples[role]
            top = (result["head_side"] == "plate") == (role == "bolt")
            target = [*place["offset"][:2], stack if top else 0]
            pose = _seat_pose(land, target, top)
            poses[key] = dict(site_mm=target, matrix=pose, source=offer[role])
        roles[key] = role
        mounted[key] = _mounted(body, pose)
        boxes[key] = _bounds(mounted[key])
    clashes, threads, checks = [], [], 0
    for first, second in combinations(mounted, 2):
        if first not in poses and second not in poses:
            continue
        checks += 1
        low, high = boxes[first]
        lo, hi = boxes[second]
        if any(a < b or c < d for a, b, c, d in zip(high, lo, hi, low, strict=True)):
            continue
        volume, shape = _overlap(mounted[first], mounted[second])
        if volume <= 0:
            continue
        pair = dict(first=first, second=second, volume_mm3=volume)
        if {roles[first], roles[second]} == {"bolt", "nut"}:
            bolt, nut = (first, second) if roles[first] == "bolt" else (second, first)
            if bolt[4:] == nut[3:]:
                x, y, _ = poses[nut]["site_mm"]
                a, b = boxes[nut]
                zone = _cylinder(a[2]-_EPS, b[2]+_EPS, samples["bolt"][2]["shank_mm"]+2*_EPS)
                zone = _mounted(zone, translate(x, y, 0)[:3])
                if math.isclose(_overlap(shape, zone)[0], volume, rel_tol=1e-7):
                    threads.append(pair)
                    continue
        clashes.append(pair)
    return dict(placements=poses, pairs_checked=checks, interferences=clashes, unresolved_thread_overlaps=threads,
                scope="single_clocking", missing=sorted({"bolt", "nut"}-samples.keys()), thread_verified=False)
