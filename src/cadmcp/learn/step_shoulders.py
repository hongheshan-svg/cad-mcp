"""Offline measurement of split cylindrical walls in millimetre STEP solids.

Reports candidate shoulders in the STEP solid frame. No automatic registration,
tolerance certification, hole intent inference or manufacturing release.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
import math
import re

from ..ir.opposed_drills import step_opposed_pairs
from .step_structure import _entities, _STRING

_EPS = 1e-5
_LIMIT = 24 * 1024**2
_NUM = re.compile(rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:E[+-]?\d+)?")


def _parse(data):
    if len(data) > _LIMIT:
        raise ValueError("STEP part exceeds the offline measurement limit")
    rows = {}

    def visit(key, kind, statement):
        if len(rows) >= 200_000:
            raise ValueError("too many STEP entities")
        value = re.sub(_STRING, b"", statement.split(b"=", 1)[1])
        rows[key] = kind, tuple(map(int, re.findall(rb"#(\d{1,12})\b", value))), b"".join(value.split())

    for _ in _entities(data, _visit=visit):
        pass
    solids = [key for key, (kind, _, _) in rows.items() if kind in (b"MANIFOLD_SOLID_BREP", b"BREP_WITH_VOIDS")]
    return rows, solids


def _millimetre_binding(rows, representations):
    # PTC exports repeat length units for dimensions. Only the solid's shape
    # representation determines the scale of the measured edges.
    if len(representations) != 1:
        raise ValueError("expected one solid shape representation")
    representation, context = representations[0]
    raw = rows[context][2]
    unit_sets = re.findall(rb"GLOBAL_UNIT_ASSIGNED_CONTEXT\(\(([^)]*)\)\)", raw)
    if len(unit_sets) != 1 or b"GEOMETRIC_REPRESENTATION_CONTEXT(3)" not in raw:
        raise ValueError("missing solid millimetre context")
    units = [int(ref) for ref in re.findall(rb"#(\d+)", unit_sets[0]) if b"LENGTH_UNIT()" in rows[int(ref)][2]]
    if len(units) != 1:
        raise ValueError("expected one assigned millimetre length unit")
    unit = base = units[0]
    value = rows[unit][2]
    if b"CONVERSION_BASED_UNIT(" in value:
        # The name is descriptive only. Verify the actual conversion chain.
        link = re.fullmatch(rb"\(CONVERSION_BASED_UNIT\(,#(\d+)\)LENGTH_UNIT\(\)NAMED_UNIT\((?:\*|#\d+)\)\)", value)
        if not link:
            raise ValueError("unsupported STEP length conversion")
        factor = rows[int(link[1])][2]
        measure = re.fullmatch(rb"LENGTH_MEASURE_WITH_UNIT\(LENGTH_MEASURE\((" + _NUM.pattern + rb")\),#(\d+)\)", factor)
        if not measure or Decimal(measure[1].decode("ascii")) != 1:
            raise ValueError("expected an exact one-to-one millimetre conversion")
        base = int(measure[2])
    named = rb"NAMED_UNIT\((?:\*|#\d+)\)"
    length = rb"LENGTH_UNIT\(\)"
    if not any(re.fullmatch(rb"\(" + attrs + rb"SI_UNIT\(\.MILLI\.,\.METRE\.\)\)", rows[base][2])
               for attrs in (length + named, named + length)):
        raise ValueError("solid length unit is not SI millimetre")
    return dict(representation=representation, context=context, unit=unit, si_mm=base)


def _angle_scale(rows, context):
    assigned, = re.findall(rb"GLOBAL_UNIT_ASSIGNED_CONTEXT\(\(([^)]*)\)\)", rows[context][2])
    units = {int(u) for u in re.findall(rb"#(\d+)", assigned) if b"PLANE_ANGLE_UNIT()" in rows[int(u)][2]}
    if len(units) != 1:
        raise ValueError("ambiguous cone angle units")
    unit, = units
    _, refs, raw = rows[unit]
    if b"SI_UNIT($,.RADIAN.)" in raw:
        return 1.
    if b"CONVERSION_BASED_UNIT" in raw and len(refs) == 1:
        _, targets, measure = rows[refs[0]]
        match = re.search(rb"PLANE_ANGLE_MEASURE\(([^)]+)\)", measure)
        if match and len(targets) == 1 and b"SI_UNIT($,.RADIAN.)" in rows[targets[0]][2]:
            scale = float(match[1])
            if math.isclose(scale, math.pi/180, rel_tol=1e-8):
                return scale
    raise ValueError("unsupported cone angle units")


class _AxisView:
    """Share STEP topology while reading 3D vectors in a cyclic axis order."""

    def __init__(self, rows, axes):
        self.rows = rows
        self.axes = axes

    def __getitem__(self, key):
        return self.rows[key]


def _vector(rows, key, kind):
    if rows[key][0] != kind:
        raise ValueError("unexpected STEP vector type")
    values = tuple(map(float, _NUM.findall(rows[key][2])))
    if len(values) != 3 or not all(map(math.isfinite, values)):
        raise ValueError("invalid STEP vector")
    if isinstance(rows, _AxisView):
        return tuple(values[i] for i in rows.axes)
    return values


def _circle(rows, key):
    kind, refs, raw = rows[key]
    if kind not in (b"CIRCLE", b"CYLINDRICAL_SURFACE"):
        raise ValueError("expected circle or cylinder")
    placement, = refs
    if rows[placement][0] != b"AXIS2_PLACEMENT_3D":
        raise ValueError("expected explicit axis placement")
    point, direction, _ = rows[placement][1]
    center = _vector(rows, point, b"CARTESIAN_POINT")
    axis = _vector(rows, direction, b"DIRECTION")
    radius = float(raw.rsplit(b",", 1)[1][:-1])
    if abs(math.hypot(*axis) - 1) > 1e-7 or not math.isfinite(radius) or radius <= 0:
        raise ValueError("invalid STEP cylinder")
    return center, axis, radius


def _ring(rows, edges):
    if len(edges) != 2 or len(set(edges)) != 2:
        return None
    a, b = (rows[e][1] for e in edges)
    if set(a[:2]) != set(b[:2]) or a[0] == a[1] or any(rows[e[2]][0] != b"CIRCLE" for e in (a, b)):
        return None
    c, axis, r = _circle(rows, a[2])
    other, normal, radius = _circle(rows, b[2])
    if math.dist(c, other) > _EPS or abs(radius - r) > _EPS or not _parallel(axis, normal):
        return None
    # The two trims must share diametrically opposite endpoints.
    points = [_vector(rows, rows[v][1][0], b"CARTESIAN_POINT") for v in a[:2]]
    if abs(math.dist(*points) - 2*r) > _EPS or any(abs(math.dist(p, c) - r) > _EPS for p in points):
        return None
    if any(abs(sum((x-y)*n for x, y, n in zip(point, c, axis, strict=True))) > _EPS for point in points):
        return None
    return c, axis, r


def _complementary(rows, edges):
    """For diametric trims, vertex order, circle axis and edge sense select a half."""
    directions = []
    for edge in edges:
        _, (a, b, curve), raw = rows[edge]
        if not raw.endswith((b",.T.)", b",.F.)")):
            return False
        sign = (1 if a < b else -1) * (1 if raw.endswith(b",.T.)") else -1)
        directions.append([sign*x for x in _circle(rows, curve)[1]])
    return math.dist(directions[0], [-x for x in directions[1]]) <= 1e-7


def _parallel(a, b):
    return min(math.dist(a, b), math.dist(a, [-v for v in b])) <= 1e-7


def _wall(rows, loops, owners, face, edges, *, outward_sheet=False, external=False):
    ring = _ring(rows, edges)
    if not ring:
        return None
    c, axis, radius = ring
    far, sides, seams = [], [], []
    for edge in edges:
        adjacent = owners[edge] - {face}
        if len(adjacent) != 1:
            return None
        side, = adjacent
        surface = rows[side][1][-1]
        # Keep external steps separate from bores. Sheets have no material side.
        sense = b",.T.)" if external or (outward_sheet and face is None) else b",.F.)"
        if rows[surface][0] != b"CYLINDRICAL_SURFACE" or not rows[side][2].endswith(sense):
            return None
        origin, normal, r = _circle(rows, surface)
        if not _parallel(axis, normal) or abs(r-radius) > _EPS or not _coaxial(c, origin, axis):
            return None
        if len(loops[side]) != 1:
            return None
        vertices = Counter(v for e in loops[side][0] for v in rows[e][1][:2])
        if not vertices or set(vertices.values()) != {2}:
            return None
        sides.append(side)
        lines = set()
        for trim in loops[side][0]:
            if trim == edge:
                continue
            geometry = rows[trim][1][-1]
            if rows[geometry][0] == b"LINE":
                lines.add(trim)
                continue
            if rows[geometry][0] != b"CIRCLE":
                return None
            end, direction, arc_radius = _circle(rows, geometry)
            if (not _parallel(axis, direction) or abs(arc_radius-radius) > _EPS
                    or not _coaxial(c, end, axis) or math.dist(c, end) <= _EPS):
                return None
            for vertex in rows[trim][1][:2]:
                point = _vector(rows, rows[vertex][1][0], b"CARTESIAN_POINT")
                if (abs(math.dist(point, end) - radius) > _EPS
                        or abs(sum((x-y)*n for x, y, n in zip(point, end, axis, strict=True))) > _EPS):
                    return None
            far.append(end)
        seams.append(lines)
    if sides[0] == sides[1] or len(seams[0] & seams[1]) != 2 or len(far) < 2:
        return None
    # A groove may remove only part of the mouth. Preserve all observed levels
    # instead of treating the longest cylinder generator as the seat depth.
    levels = []
    for end in sorted(far, key=lambda point: math.dist(point, c)):
        if not levels or math.dist(levels[-1], end) > _EPS:
            levels.append(end)
    if any(abs(math.dist(end, levels[0]) + math.dist(c, levels[0]) - math.dist(c, end)) > _EPS for end in levels):
        return None
    return c, axis, radius, levels, sides


def _coaxial(a, b, axis):
    delta = [x-y for x, y in zip(a, b, strict=True)]
    along = sum(d*n for d, n in zip(delta, axis, strict=True))
    return math.dist(delta, [along*n for n in axis]) <= _EPS


def measure_step_shoulders(data: bytes, *, all_solids=False, solid_id=None, surface_edges=False):
    """Trace internal and external steps separately from a shared annular plane."""
    try:
        return _measure(data, all_solids=all_solids, solid_id=solid_id, surface_edges=surface_edges)
    except (KeyError, IndexError, OverflowError, InvalidOperation) as exc:
        raise ValueError("invalid STEP references or geometry") from exc


def _frame_evidence(rows, edges, poles):
    """Bound the observed vertices and complete split circles, including round stock."""
    pairs = defaultdict(list)
    vertices = set(poles)
    for edge in edges:
        a, b, curve = rows[edge][1]
        vertices.update((a, b))
        if rows[curve][0] == b"CIRCLE":
            pairs[tuple(sorted((a, b)))].append(edge)
    points = [_vector(rows, rows[v][1][0], b"CARTESIAN_POINT") for v in vertices]
    rings = []
    for group in pairs.values():
        if ring := _ring(rows, group):
            center, axis, radius = ring
            rings.append(dict(center_mm=center, axis=axis, diameter_mm=2*radius))
            for sign in (-1, 1):
                points.append(tuple(x + sign*radius*math.sqrt(max(0., 1-n*n))
                                    for x, n in zip(center, axis, strict=True)))
    if not points:
        raise ValueError("no STEP frame evidence")
    return dict(observed_bounds_mm=[[min(coords), max(coords)] for coords in zip(*points, strict=True)],
                split_circles=rings)


def _shells(rows, solids):
    """Validate ownership before treating a shell as a possible mounting surface."""
    claimed = set()
    faces = set()
    result = {}
    for solid in solids:
        kind, refs, _ = rows[solid]
        outer, *voids = refs
        if (kind == b"BREP_WITH_VOIDS") != bool(voids):
            raise ValueError("invalid STEP solid shell list")
        inner = []
        for oriented in voids:
            tag, links, raw = rows[oriented]
            if tag != b"ORIENTED_CLOSED_SHELL" or not raw.endswith((b",.T.)", b",.F.)")):
                raise ValueError("invalid STEP void shell")
            shell, = links
            inner.append(shell)
        for shell in (outer, *inner):
            tag, members, _ = rows[shell]
            if tag != b"CLOSED_SHELL" or not members or shell in claimed:
                raise ValueError("expected distinct closed STEP shells")
            claimed.add(shell)
            for face in members:
                if face in faces or rows[face][0] != b"ADVANCED_FACE":
                    raise ValueError("duplicate or unsupported STEP shell face")
                faces.add(face)
        result[solid] = outer, inner
    return result


def _sibling_shells(rows, binding):
    """Only compare raw coordinates of sibling representations in the same local frame."""
    context, rep = binding["context"], binding["representation"]
    parents = defaultdict(list)
    for tag, refs, _ in rows.values():
        if tag == b"SHAPE_REPRESENTATION_RELATIONSHIP" and len(refs) == 2:
            parents[refs[1]].append(refs[0])
    if len(parents[rep]) != 1:
        return set()
    parent, = parents[rep]
    if rows[parent][0] != b"SHAPE_REPRESENTATION" or rows[parent][1][-1] != context:
        return set()

    def frame(k):
        placement, _, ctx = rows[k][1]
        if ctx != context or rows[placement][0] != b"AXIS2_PLACEMENT_3D":
            raise ValueError("different local frame")
        origin, axis, ref = rows[placement][1]
        return (_vector(rows, origin, b"CARTESIAN_POINT"), _vector(rows, axis, b"DIRECTION"),
                _vector(rows, ref, b"DIRECTION"))

    base = frame(rep)
    linked = Counter()
    for key, (tag, refs, _) in rows.items():
        if (tag == b"MANIFOLD_SURFACE_SHAPE_REPRESENTATION" and parents[key] == [parent]
                and frame(key) == base and rows[refs[1]][0] == b"SHELL_BASED_SURFACE_MODEL"):
            linked.update(rows[refs[1]][1])
    return {k for k, count in linked.items() if count == 1 and rows[k][0] == b"OPEN_SHELL"}


def _annular_sheet(rows, shell):
    """Measure a split cylinder with a single annular end, independent of part axes."""
    if len(set(rows[shell][1])) != 3 or len(rows[shell][1]) != 3:
        return
    loops, owners, poles = _shell_topology(rows, shell)
    planes = [f for f in loops if rows[rows[f][1][-1]][0] == b"PLANE"]
    if poles or len(planes) != 1 or len(loops[planes[0]]) != 2:
        return
    plane, = planes
    bands = loops[plane]
    rings = [_ring(rows, edges) for edges in bands]
    if not all(rings) or not all(_complementary(rows, edges) for edges in bands):
        return
    outer, inner = sorted(range(2), key=lambda i: -rings[i][2])
    center, axis, radius = rings[outer]
    point, normal, bore = rings[inner]
    placement, = rows[rows[plane][1][-1]][1]
    origin, direction, _ = rows[placement][1]
    offset = _vector(rows, origin, b"CARTESIAN_POINT")
    if (not _parallel(normal, axis) or not _parallel(_vector(rows, direction, b"DIRECTION"), axis)
            or abs(math.fsum((x-y)*n for x, y, n in zip(offset, center, axis))) > _EPS
            or math.dist(center, point) > _EPS or radius-bore <= _EPS
            or any(owners[e] != {plane} for e in bands[inner])):
        return
    wall = _wall(rows, loops, owners, plane, bands[outer])
    if not wall or len(wall[3]) != 1 or any(len(loops[f][0]) != 4 for f in wall[4]):
        return
    free = [e for e, faces in owners.items() if len(faces) == 1 and e not in bands[inner]]
    mouth = _ring(rows, free)
    if (not mouth or not _complementary(rows, free) or not _parallel(mouth[1], axis)
            or math.dist(mouth[0], wall[3][0]) > _EPS or abs(mouth[2]-radius) > _EPS):
        return
    return mouth[0], center, 2*radius, 2*bore


def _pilot_sheets(rows, report):
    pilots = report["blind_pilots"]
    if not pilots:
        return []
    try:
        shells = _sibling_shells(rows, report["length_binding"])
        solid_faces = set(rows[report["outer_shell"]][1])
    except (ValueError, IndexError, KeyError):
        return []
    if len(shells)*len(pilots) > 262144:
        return []
    matches = defaultdict(list)
    for shell in sorted(shells):
        if solid_faces.intersection(rows[shell][1]):
            continue
        try:
            band = _annular_sheet(rows, shell)
        except (ValueError, IndexError, KeyError):
            continue
        if not band:
            continue
        entry, end, diameter, bore = band
        span = math.dist(entry, end)
        hits = []
        for i, pilot in enumerate(pilots):
            target = [x+span*n for x, n in zip(pilot["rim_center_mm"], pilot["inward"])]
            if (math.dist(entry, pilot["rim_center_mm"]) <= _EPS and math.dist(end, target) <= _EPS
                    and abs(bore-pilot["pilot_diameter_mm"]) <= _EPS):
                hits.append(i)
        if len(hits) == 1:
            i, = hits
            remaining = pilots[i]["straight_depth_mm"]-span
            matches[i].append(dict(shell=shell, rim_edges=pilots[i]["rim_edges"], entry_mm=entry,
                                   surface_diameter_mm=diameter, pilot_diameter_mm=bore, span_mm=span,
                                   straight_remainder_mm=remaining, within_straight=remaining > _EPS,
                                   thread_confirmed=False))
    return [items[0] for items in matches.values() if len(items) == 1]


def _spatial_edges(rows):
    # OCP roundtrips wrap the 3-D curve in a SURFACE_CURVE. Never follow
    # either 2-D pcurve as if it described the rim in model coordinates.
    for key, (kind, refs, raw) in rows.items():
        if kind != b"EDGE_CURVE" or len(refs) != 3:
            continue
        wrapper, links, text = rows[refs[-1]]
        if (wrapper == b"SURFACE_CURVE" and len(links) == 3
                and re.fullmatch(rb"SURFACE_CURVE\(,#\d+,\(#\d+,#\d+\),\.(?:PCURVE_S[12]|CURVE_3D)\.\)", text)
                and all(rows[k][0] == b"PCURVE" for k in links[1:])
                and rows[links[0]][0] in (b"LINE", b"CIRCLE")):
            rows[key] = kind, (*refs[:2], links[0]), raw


def _measure(data, *, all_solids=False, solid_id=None, surface_edges=False):
    rows, solids = _parse(data)
    if surface_edges:
        _spatial_edges(rows)
    if all_solids and solid_id is not None:
        raise ValueError("select either one solid or all solids")
    if solid_id is not None and solid_id not in solids:
        raise ValueError(f"unknown STEP solid #{solid_id}")
    if not all_solids and solid_id is None and len(solids) != 1:
        raise ValueError(f"expected one STEP solid, found {len(solids)}; use --all-solids to inspect")
    shells = _shells(rows, solids)
    digest = hashlib.sha256(data).hexdigest()
    surfaces = [key for key, (kind, _, _) in rows.items() if kind == b"OPEN_SHELL"]
    representations = defaultdict(list)
    for key, (kind, refs, _) in rows.items():
        if kind == b"ADVANCED_BREP_SHAPE_REPRESENTATION":
            for item in refs[:-1]:
                if item in shells:
                    representations[item].append((key, refs[-1]))
    reports = []
    for solid, (shell, inner) in shells.items():
        if solid_id is not None and solid != solid_id:
            continue
        binding = _millimetre_binding(rows, representations[solid])
        report = _measure_outer(rows, solid, shell, digest, binding)
        report.update(outer_shell=shell, excluded_void_shells=inner)
        report["pilot_surface_candidates"] = _pilot_sheets(rows, report) if len(solids) == 1 and not inner and surfaces else []
        reports.append(report)
    if all_solids:
        return dict(sha256=digest, solids=reports, excluded_open_shells=surfaces,
                    status="outer_shells_measured" if reports else "no_supported_solid",
                    scope="solid_local_coordinates", production_release=False)
    return dict(reports[0], excluded_open_shells=surfaces, source_solid_count=len(solids))


def _shell_topology(rows, shell):
    loops, owners, poles = {}, defaultdict(set), set()
    for face in rows[shell][1]:
        if rows[face][0] != b"ADVANCED_FACE":
            raise ValueError("unsupported STEP face")
        if face in loops:
            raise ValueError("duplicate STEP face")
        loops[face] = []
        for bound in rows[face][1][:-1]:
            if rows[bound][0] not in (b"FACE_BOUND", b"FACE_OUTER_BOUND"):
                raise ValueError("unsupported STEP face bound")
            loop, = rows[bound][1]
            # Vertex-only trims on curved surfaces contribute to the observed
            # bounds but cannot serve as circular edges of a shoulder.
            if (rows[loop][0] == b"VERTEX_LOOP"
                    and rows[rows[face][1][-1]][0] in (b"CONICAL_SURFACE", b"SPHERICAL_SURFACE", b"TOROIDAL_SURFACE")):
                pole, = rows[loop][1]
                if rows[pole][0] != b"VERTEX_POINT":
                    raise ValueError("invalid STEP pole")
                poles.add(pole)
                continue
            if rows[loop][0] != b"EDGE_LOOP":
                raise ValueError("unsupported STEP boundary")
            edges = [rows[o][1][0] for o in rows[loop][1]]
            if any(rows[o][0] != b"ORIENTED_EDGE" for o in rows[loop][1]) or any(
                    rows[e][0] != b"EDGE_CURVE" for e in edges):
                raise ValueError("unsupported STEP edge")
            loops[face].append(edges)
            for edge in edges:
                owners[edge].add(face)
    return loops, owners, poles


def _drill_tip(rows, loops, owners, hole, context):
    """Accept only a pair of complete inward cones sharing two straight generators."""
    center, = hole["exits_mm"]
    shoulder = hole["shoulder_mm"]
    length = math.dist(center, shoulder)
    if length <= _EPS:
        return None
    outward = tuple((a-b)/length for a, b in zip(shoulder, center))
    arcs, cones = [], set()
    for wall in hole["inner_faces"]:
        if len(loops[wall]) != 1 or len(loops[wall][0]) != 4:
            return None
        rim = [e for e in loops[wall][0] if rows[rows[e][1][-1]][0] == b"CIRCLE"
               and hole["shoulder_face"] not in owners[e]]
        if len(rim) != 1 or len(owners[rim[0]]) != 2:
            return None
        cones.update(owners[rim[0]]-{wall})
        arcs.extend(rim)
    ring = _ring(rows, arcs)
    radius = hole["bore_diameter_mm"]/2
    if (len(cones) != 2 or not ring or math.dist(center, ring[0]) > _EPS
            or not _parallel(outward, ring[1]) or abs(radius-ring[2]) > _EPS):
        return None
    vertices = set(rows[arcs[0]][1][:2])
    angles = []
    for face in sorted(cones):
        kind, refs, raw = rows[rows[face][1][-1]]
        if (kind != b"CONICAL_SURFACE" or not rows[face][2].endswith(b",.F.)")
                or len(loops[face]) != 1 or len(loops[face][0]) != 3):
            return None
        seams = set(loops[face][0])-set(arcs)
        if len(seams) != 2 or any(owners[e] != cones or rows[rows[e][1][-1]][0] != b"LINE"
                                  for e in seams):
            return None
        a, b = (set(rows[e][1][:2]) for e in seams)
        if len(a & b) != 1 or a ^ b != vertices:
            return None
        apex, = a & b
        tip = _vector(rows, rows[apex][1][0], b"CARTESIAN_POINT")
        placement, = refs
        o, n, _ = rows[placement][1]
        origin = _vector(rows, o, b"CARTESIAN_POINT")
        axis = _vector(rows, n, b"DIRECTION")
        _, r, angle = raw[:-1].rsplit(b",", 2)
        half = float(angle)*_angle_scale(rows, context)
        if not 0 < half < math.pi/2 or not float(r) >= 0 or math.dist(axis, outward) > 1e-7:
            return None
        slope = math.tan(half)
        if (math.dist(tip, [v-u*radius/slope for v, u in zip(center, axis)]) > _EPS
                or math.dist(origin, [v+u*float(r)/slope for v, u in zip(tip, axis)]) > _EPS):
            return None
        angles.append(math.degrees(2*half))
    if abs(angles[0]-angles[1]) > 1e-7:
        return None
    return dict(apex_mm=tip, length_mm=math.dist(center, tip), angle_deg=angles[0], faces=sorted(cones))


def _planar_entry(rows, face, edges):
    if not rows[face][2].endswith((b",.T.)", b",.F.)")):
        return None
    ring = _ring(rows, edges)
    if not ring or not _complementary(rows, edges):
        return None
    center, axis, radius = ring
    placement, = rows[rows[face][1][-1]][1]
    if rows[placement][0] != b"AXIS2_PLACEMENT_3D":
        return None
    origin, direction, _ = rows[placement][1]
    normal = _vector(rows, direction, b"DIRECTION")
    base = _vector(rows, origin, b"CARTESIAN_POINT")
    sign = -1 if rows[face][2].endswith(b",.T.)") else 1
    inward = tuple(sign*n for n in normal)
    if not _parallel(axis, normal) or abs(sum((x-y)*n for x, y, n in zip(center, base, normal))) > _EPS:
        return None
    return dict(plane_face=face, rim_edges=sorted(edges), rim_center_mm=center, inward=inward,
                pilot_diameter_mm=2*radius)


def _straight_pilot(rows, loops, owners, face, edges, entry):
    """Trace one planar rim to the opposite end of an unbroken split cylinder."""
    wall = _wall(rows, loops, owners, face, edges)
    if not wall or len(wall[3]) != 1:
        return None
    center, axis, _, levels, sides = wall
    end, = levels
    length = math.dist(center, end)
    if math.dist(end, [x+length*n for x, n in zip(center, entry["inward"])]) > _EPS:
        return None
    far = [e for s in sides for e in loops[s][0] if e not in edges and rows[rows[e][1][-1]][0] == b"CIRCLE"]
    if not _ring(rows, far) or not _complementary(rows, far):
        return None
    for s in sides:
        for e in loops[s][0]:
            if e in edges or e in far:
                continue
            if owners[e] != set(sides):
                return None
            vertices = [_vector(rows, rows[v][1][0], b"CARTESIAN_POINT") for v in rows[e][1][:2]]
            if abs(math.dist(*vertices)-length) > _EPS or not _coaxial(*vertices, axis):
                return None
    return dict(entry, wall_faces=sorted(sides), straight_depth_mm=length), sorted(far), end


def _oblique_exit(rows, loops, owners, entry):
    """Nominal cylinder/plane intersection, not a fit to the exported spline trims."""
    face, edges = entry["plane_face"], entry["rim_edges"]
    center, axis = entry["rim_center_mm"], entry["inward"]
    radius = entry["pilot_diameter_mm"]/2

    def point(vertex):
        return _vector(rows, rows[vertex][1][0], b"CARTESIAN_POINT")

    def dot(a, b):
        return math.fsum(x*y for x, y in zip(a, b))

    def delta(a, b):
        return tuple(x-y for x, y in zip(a, b))

    sides, seams, far = set(), [], []
    for edge in edges:
        side, = owners[edge]-{face}
        surface = rows[side][1][-1]
        if (rows[surface][0] != b"CYLINDRICAL_SURFACE" or not rows[side][2].endswith(b",.F.)")
                or len(loops[side]) != 1 or len(set(loops[side][0])) != 4 or len(loops[side][0]) != 4):
            return
        origin, direction, r = _circle(rows, surface)
        if not _parallel(axis, direction) or abs(r-radius) > _EPS or not _coaxial(center, origin, axis):
            return
        sides.add(side)
        other = set(loops[side][0])-{edge}
        lines = {e for e in other if rows[rows[e][1][-1]][0] == b"LINE"}
        if len(other) != 3 or len(lines) != 2:
            return
        trim, = other-lines
        if rows[rows[trim][1][-1]][0] != b"B_SPLINE_CURVE_WITH_KNOTS" or len(owners[trim]) != 2:
            return
        seams.append(lines)
        far.append(trim)
    if len(sides) != 2 or seams[0] != seams[1] or len(set(far)) != 2:
        return
    near_vertices = set(rows[edges[0]][1][:2])
    far_vertices = set(rows[far[0]][1][:2])
    if len(far_vertices) != 2 or set(rows[far[1]][1][:2]) != far_vertices:
        return
    if {v for e in seams[0] for v in rows[e][1][:2]} != near_vertices | far_vertices:
        return
    for e in seams[0]:
        a, b = rows[e][1][:2]
        if b in near_vertices:
            a, b = b, a
        if (owners[e] != sides or a not in near_vertices or b not in far_vertices
                or not _coaxial(point(a), point(b), axis) or dot(delta(point(b), point(a)), axis) <= _EPS):
            return
    exit_face, = owners[far[0]] & owners[far[1]]
    plane = rows[exit_face][1][-1]
    if (exit_face == face or rows[plane][0] != b"PLANE" or len(loops[exit_face]) < 2
            or not any(rows[bound][0] == b"FACE_BOUND" and sorted(loop) == sorted(far)
                       for bound, loop in zip(rows[exit_face][1][:-1], loops[exit_face]))
            or not rows[exit_face][2].endswith((b",.T.)", b",.F.)"))):
        return
    placement, = rows[plane][1]
    if rows[placement][0] != b"AXIS2_PLACEMENT_3D":
        return
    p, n, _ = rows[placement][1]
    base = _vector(rows, p, b"CARTESIAN_POINT")
    normal = _vector(rows, n, b"DIRECTION")
    if rows[exit_face][2].endswith(b",.F.)"):
        normal = tuple(-x for x in normal)
    cosine = dot(axis, normal)
    if abs(math.hypot(*normal)-1) > 1e-7 or not 1e-6 < cosine < 1-1e-10:
        return
    # The two trims must leave the shared seam on opposite sides of the axial plane.
    radial = delta(point(rows[edges[0]][1][0]), center)
    x, y, z = radial
    i, j, k = axis
    transverse = ((j*z-k*y)/radius, (k*x-i*z)/radius, (i*y-j*x)/radius)
    signs = set()
    for e in far:
        a, b, curve = rows[e][1]
        controls = [_vector(rows, v, b"CARTESIAN_POINT") for v in rows[curve][1]]
        if (len(controls) < 3 or any(abs(dot(delta(v, base), normal)) > _EPS for v in controls)
                or not all(any(math.dist(point(t), v) <= _EPS for v in (controls[0], controls[-1]))
                           for t in (a, b))):
            return
        offsets = [dot(delta(v, center), transverse) for v in controls]
        if min(offsets) < -_EPS and max(offsets) > _EPS:
            return
        if max(map(abs, offsets)) < radius-_EPS:
            return
        signs.add(max(offsets) > _EPS)
    if len(signs) != 2:
        return
    middle = dot(delta(base, center), normal)/cosine
    spread = radius*math.sqrt(1-cosine*cosine)/cosine
    if middle-spread <= _EPS:
        return
    return dict(entry, wall_faces=sorted(sides), exit_face=exit_face, exit_edges=sorted(far),
                inclination_deg=math.degrees(math.acos(cosine)), axial_depth_mm=middle,
                min_depth_mm=middle-spread, max_depth_mm=middle+spread,
                scope="nominal_cylinder_plane_intersection", thread_confirmed=False)


def _point_exit(rows, loops, owners, context, pilot, near, start):
    """Follow an uninterrupted bore through a narrowing cone to a second planar opening."""
    walls = set(pilot["wall_faces"])
    cones = set.union(*(owners[e] for e in near))-walls
    if len(cones) != 2 or any(len(owners[e]) != 2 for e in near):
        return
    axis = pilot["inward"]
    radius = pilot["pilot_diameter_mm"]/2
    far, angles, joins, trims = [], [], set(), set()
    for face in sorted(cones):
        kind, refs, raw = rows[rows[face][1][-1]]
        if (kind != b"CONICAL_SURFACE" or not rows[face][2].endswith(b",.F.)")
                or len(loops[face]) != 1 or len(loops[face][0]) != 4):
            return
        boundary = set(loops[face][0])
        seams = {e for e in boundary if rows[rows[e][1][-1]][0] == b"LINE"}
        if (len(boundary & set(near)) != 1 or len(seams) != 2
                or any(owners[e] != cones for e in seams)):
            return
        joins.update(seams)
        trims.update(boundary & set(near))
        edge, = boundary-seams-set(near)
        if rows[rows[edge][1][-1]][0] != b"CIRCLE" or len(owners[edge]) != 2:
            return
        far.append(edge)
        placement, = refs
        o, n, _ = rows[placement][1]
        origin = _vector(rows, o, b"CARTESIAN_POINT")
        normal = _vector(rows, n, b"DIRECTION")
        _, r, angle = raw[:-1].rsplit(b",", 2)
        half = float(angle)*_angle_scale(rows, context)
        if (not 0 < half < math.pi/2 or not math.isfinite(float(r)) or float(r) < 0
                or math.dist(normal, [-v for v in axis]) > 1e-7):
            return
        # The cone's STEP reference circle need not coincide with either trim.
        plane = [x+(radius-float(r))/math.tan(half)*u for x, u in zip(start, axis)]
        if math.dist(origin, plane) > _EPS:
            return
        angles.append(half)
    if len(joins) != 2 or trims != set(near) or len(set(far)) != 2 or abs(angles[0]-angles[1]) > 1e-9:
        return
    floor, = set.union(*(owners[e] for e in far))-cones
    if (floor == pilot["plane_face"] or rows[rows[floor][1][-1]][0] != b"PLANE"
            or len(loops[floor]) < 2 or not any(
                set(loop) == set(far) and len(loop) == 2 and rows[bound][0] != b"FACE_OUTER_BOUND"
                for bound, loop in zip(rows[floor][1][:-1], loops[floor]))):
        return
    exit_rim = _planar_entry(rows, floor, far)
    if not exit_rim or math.dist(axis, [-v for v in exit_rim["inward"]]) > 1e-7:
        return
    end = exit_rim["rim_center_mm"]
    depth = math.dist(start, end)
    small = exit_rim["pilot_diameter_mm"]/2
    if (depth <= _EPS or not _EPS < small < radius-_EPS
            or math.dist(end, [x+depth*u for x, u in zip(start, axis)]) > _EPS
            or abs(radius-small-depth*math.tan(angles[0])) > _EPS):
        return
    for seam in joins:
        a, b = rows[seam][1][:2]
        if a not in rows[near[0]][1][:2]:
            a, b = b, a
        if a not in rows[near[0]][1][:2] or b not in rows[far[0]][1][:2]:
            return
        v, w = [_vector(rows, rows[k][1][0], b"CARTESIAN_POINT") for k in (a, b)]
        if abs(math.dist(v, w)-math.hypot(depth, radius-small)) > _EPS:
            return
    return dict(pilot, transition_mm=start, cone_faces=sorted(cones), cone_depth_mm=depth,
                included_angle_deg=math.degrees(2*angles[0]), exit_center_mm=end, exit_face=floor,
                exit_edges=sorted(far), exit_diameter_mm=small*2, axial_depth_mm=pilot["straight_depth_mm"]+depth)


def _blind_pilots(rows, loops, owners, context, *, through=None, entries=None, oblique=None, point_exits=None):
    paired = defaultdict(list)
    for face, bounds in loops.items():
        if len(bounds) < 2 or rows[rows[face][1][-1]][0] != b"PLANE":
            continue
        for bound, edges in zip(rows[face][1][:-1], bounds):
            if len(edges) != 2 or rows[bound][0] == b"FACE_OUTER_BOUND":
                continue
            try:
                entry = _planar_entry(rows, face, edges)
                if not entry:
                    continue
                if entries is not None:
                    entries.append(entry)
                wall = _straight_pilot(rows, loops, owners, face, edges, entry)
                if not wall:
                    if oblique is not None and (exit_data := _oblique_exit(rows, loops, owners, entry)):
                        oblique.append(exit_data)
                    continue
                pilot, far, end = wall
                if through is not None:
                    paired[tuple(pilot["wall_faces"])].append((pilot, far, end))
                center = pilot["rim_center_mm"]
                tip = _drill_tip(rows, loops, owners, dict(exits_mm=[end], shoulder_mm=center,
                                 shoulder_face=face, inner_faces=pilot["wall_faces"],
                                 bore_diameter_mm=pilot["pilot_diameter_mm"]), context)
                if not tip and point_exits is not None:
                    opening = _point_exit(rows, loops, owners, context, pilot, far, end)
                    if opening:
                        point_exits.append(opening)
            except (ValueError, KeyError, IndexError, OverflowError):
                continue
            if tip:
                yield dict(pilot, total_depth_mm=math.dist(center, tip["apex_mm"]), tip=tip)
    for ends in paired.values():
        if len(ends) != 2:
            continue
        (a, far_a, end_a), (b, far_b, end_b) = ends
        if (a["plane_face"] != b["plane_face"] and far_a == b["rim_edges"] and far_b == a["rim_edges"]
                and math.dist(end_a, b["rim_center_mm"]) <= _EPS and math.dist(end_b, a["rim_center_mm"]) <= _EPS
                and math.dist(a["inward"], [-n for n in b["inward"]]) <= 1e-7):
            through.append([a, b])


def _rim_depths(rows, plane, pair, owners, uses, hits):
    """Bound uninterrupted wall length from a planar split rim to a known trim point."""
    if len(pair) != 2 or any(uses[e] != 2 or len(owners[e]) != 2 for e in pair):
        return
    faces = [next(iter(owners[e] - {plane})) for e in pair]
    if faces[0] == faces[1] or not any(f in hits for f in faces):
        return
    surfaces = [rows[f][1][-1] for f in faces]
    if (not rows[plane][2].endswith((b",.T.)", b",.F.)"))
            or any(not rows[f][2].endswith(b",.F.)") for f in faces)
            or any(rows[s][0] != b"CYLINDRICAL_SURFACE" for s in surfaces)):
        return
    try:
        ring = _ring(rows, pair)
        if not ring or not _complementary(rows, pair):
            return
        center, axis, radius = ring
        placement, = rows[rows[plane][1][-1]][1]
        if rows[placement][0] != b"AXIS2_PLACEMENT_3D":
            return
        origin, direction, _ = rows[placement][1]
        normal = _vector(rows, direction, b"DIRECTION")
        base = _vector(rows, origin, b"CARTESIAN_POINT")
        if (not _parallel(axis, normal)
                or abs(sum((x-y)*n for x, y, n in zip(center, base, normal))) > _EPS):
            return
        for surface in surfaces:
            p, a, r = _circle(rows, surface)
            if not _parallel(axis, a) or abs(radius-r) > _EPS or not _coaxial(center, p, a):
                return
    except (ValueError, KeyError, IndexError):
        return
    sign = -1 if rows[plane][2].endswith(b",.T.)") else 1
    inward = tuple(sign*x / math.hypot(*normal) for x in normal)
    for face in faces:
        for hit in hits.get(face, ()):
            depths = [sum((x-y)*n for x, y, n in zip(point, center, inward))
                      for point in hit["endpoints_mm"]]
            if min(depths) > _EPS and all(map(math.isfinite, depths)):
                hit["rim_depths"].append(dict(wall_face=face, plane_face=plane, rim_edges=sorted(pair),
                                              rim_center_mm=center,
                                              inward=inward, endpoint_depths_mm=depths,
                                              uninterrupted_wall_upper_bound_mm=min(depths)))


def _cross_drill_edges(rows, loops, owners):
    """Local trim evidence only. Split faces can yield several edges per junction."""
    uses = Counter(e for bounds in loops.values() for bound in bounds for e in bound)
    hits = defaultdict(list)
    results = []
    for edge, faces in owners.items():
        if len(faces) != 2 or uses[edge] != 2:
            continue
        start, end, curve = rows[edge][1]
        if rows[curve][0] not in (b"B_SPLINE_CURVE_WITH_KNOTS", b"ELLIPSE"):
            continue
        ids = sorted(faces)
        surfaces = [rows[f][1][-1] for f in ids]
        if any(not rows[f][2].endswith(b",.F.)") for f in ids) or any(
                rows[s][0] != b"CYLINDRICAL_SURFACE" for s in surfaces):
            continue
        if any(rows[v][0] != b"VERTEX_POINT" or len(rows[v][1]) != 1 for v in (start, end)):
            continue
        try:
            walls = [_circle(rows, s) for s in surfaces]
            points = [_vector(rows, rows[v][1][0], b"CARTESIAN_POINT") for v in (start, end)]
        except (ValueError, IndexError, KeyError):
            continue
        (p, a, r), (q, b, t) = walls
        if abs(sum(x*y for x, y in zip(a, b))) > 1e-7 or math.dist(*points) <= _EPS:
            continue
        normal = (a[1]*b[2] - a[2]*b[1], a[2]*b[0] - a[0]*b[2], a[0]*b[1] - a[1]*b[0])
        gap = abs(sum((x-y)*n for x, y, n in zip(p, q, normal))) / math.hypot(*normal)
        if not gap < r + t - _EPS:
            continue
        if not all(abs(_axis_distance(v, c, axis) - radius) <= _EPS
                   for v in points for c, axis, radius in walls):
            continue
        hit = dict(edge=edge, endpoints_mm=points, axis_distance_mm=gap, rim_depths=[],
                   walls=[dict(face=f, origin_mm=c, axis=axis, radius_mm=radius)
                          for f, (c, axis, radius) in zip(ids, walls)])
        results.append(hit)
        for face in ids:
            hits[face].append(hit)
    if results:
        for plane, bounds in loops.items():
            if rows[rows[plane][1][-1]][0] == b"PLANE":
                for pair in bounds:
                    _rim_depths(rows, plane, pair, owners, uses, hits)
    return results


def _axis_distance(point, origin, axis):
    delta = [x-y for x, y in zip(point, origin)]
    along = sum(d*n for d, n in zip(delta, axis)) / sum(n*n for n in axis)
    return math.dist(delta, [along*n for n in axis])


def _measure_outer(rows, solid, shell, digest, binding):
    loops, owners, poles = _shell_topology(rows, shell)
    results, external_steps = [], []
    for face, bounds in loops.items():
        if len(bounds) != 2 or rows[rows[face][1][-1]][0] != b"PLANE":
            continue
        walls = [_wall(rows, loops, owners, face, edges) for edges in bounds]
        external = not any(walls)
        if external:
            walls = [_wall(rows, loops, owners, face, edges, external=True) for edges in bounds]
        if not all(walls):
            continue
        large, small = sorted(walls, key=lambda w: -w[2])
        c, axis, radius, entries, outer = large
        center, normal, r, exits, inner = small
        plane, = rows[rows[face][1][-1]][1]
        origin, direction, _ = rows[plane][1]
        plane_axis = _vector(rows, direction, b"DIRECTION")
        offset = _vector(rows, origin, b"CARTESIAN_POINT")
        if (not _parallel(axis, plane_axis)
                or abs(sum((x-y)*n for x, y, n in zip(c, offset, plane_axis, strict=True))) > _EPS):
            continue
        depths = [math.dist(c, entry) for entry in entries]
        webs = [math.dist(c, point) for point in exits]
        if (radius-r <= _EPS or math.dist(c, center) > _EPS or not _parallel(axis, normal)
                or abs(math.dist(entries[0], exits[0]) - depths[0] - webs[0]) > _EPS):
            continue
        if external:
            # The annular face must point from the larger cylinder to the smaller.
            # Restrict evidence to uninterrupted half-walls with one far rim.
            if (len(entries) != 1 or len(exits) != 1
                    or any(len(loops[f][0]) != 4 for f in outer + inner)):
                continue
            if not all(_complementary(rows, edges) for edges in bounds):
                continue
            sense = rows[face][2]
            if not sense.endswith((b",.T.)", b",.F.)")):
                continue
            sign = 1 if sense.endswith(b",.T.)") else -1
            outward = tuple(sign*n for n in plane_axis)
            if sum((x-y)*n for x, y, n in zip(exits[0], c, outward, strict=True)) <= _EPS:
                continue
            external_steps.append(dict(shoulder_face=face, shoulder_mm=c, outward=outward,
                                       large_faces=outer, small_faces=inner,
                                       outer_diameter_mm=2*radius, inner_diameter_mm=2*r,
                                       large_wall_span_mm=depths[0], small_wall_span_mm=webs[0],
                                       transition="sharp_as_modelled", tolerance_verified=False))
            continue
        # Only complementary trims prove that the direct wall junction
        # extends around the complete inner rim of the planar shoulder.
        edges = bounds[0] if walls[0] is small else bounds[1]
        junction = None
        if _complementary(rows, edges):
            junction = dict(transition="sharp_as_modelled", inner_edges=list(edges),
                            adjacent_cylinder_faces=inner, tolerance_verified=False)
        results.append(dict(shoulder_face=face, outer_faces=outer, inner_faces=inner,
                            bore_junction=junction,
                            entries_mm=entries, shoulder_mm=c, exits_mm=exits,
                            seat_diameter_mm=2*radius, bore_diameter_mm=2*r,
                            observed_depths_mm=depths, observed_webs_mm=webs))
    through, entries, oblique, point_exits = [], [], [], []
    pilots = list(_blind_pilots(rows, loops, owners, binding["context"], through=through,
                                entries=entries, oblique=oblique, point_exits=point_exits))
    shoulders = {r["shoulder_face"] for r in results}
    for ends in through:
        for rim in ends:
            rim["identified_shoulder"] = rim["plane_face"] in shoulders
    return dict(sha256=digest, solid=solid, length_binding=binding, candidates=results, external_steps=external_steps,
                plane_to_plane_bores=through, oblique_exits=oblique, planar_rims=entries, blind_pilots=pilots,
                point_exits=[p for p in point_exits if p["plane_face"] not in shoulders
                             and p["exit_face"] not in shoulders],
                opposed_drill_pairs=step_opposed_pairs(pilots),
                cross_drill_edges=_cross_drill_edges(rows, loops, owners),
                scope="split_cylindrical_shoulders_only", production_release=False,
                vertex_only_trims=sorted(poles), frame=_frame_evidence(rows, owners, poles))


def review_step_shoulders(path, *, all_solids=False, solid_id=None):
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    return measure_step_shoulders(data, all_solids=all_solids, solid_id=solid_id)
