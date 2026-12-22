"""Inventor sheet-metal features, verified native unfolding, and manufacturing DXF."""
from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ...ir.resolve import bend_development, flange_development
from ..base import BuildResult
from ..dxf import read_ascii_dxf
from .adapter import MM, _destination, _items, _length_name, _regen
from .assembly import add_part_coordinate_systems
from .flat_geometry import DevelopedBlank, rectangle_bounds

SUBTYPE = "{9C464203-9BAE-11D3-8BAD-0060B0CE6BB4}"
THICKNESS = "CADMCP_Thickness"
RADIUS = "CADMCP_BendRadius"
HEIGHT = "CADMCP_FlangeHeight_"
EDGES = {"front": (1, 0), "back": (1, 1), "left": (0, 0), "right": (0, 1)}
EPS = 1e-4
FLAT_DXF = ("FLAT PATTERN DXF?AcadVersion=2007&OuterProfileLayer=CUT_OUTER&InteriorProfilesLayer=CUT_INNER"
            "&BendUpLayer=BEND_UP&BendDownLayer=BEND_DOWN&MergeProfilesIntoPolyline=True&RebaseGeometry=True"
            "&TrimCenterlinesAtContour=True&InvisibleLayers=IV_TANGENT;IV_ARC_CENTERS;IV_TOOL_CENTER;IV_TOOL_CENTER_DOWN;"
            "IV_FEATURE_PROFILES;IV_FEATURE_PROFILES_DOWN;IV_ALTREP_FRONT;IV_ALTREP_BACK;IV_UNCONSUMED_SKETCHES;"
            "IV_UNCONSUMED_SKETCH_CONSTRUCTION;IV_ROLL_TANGENT;IV_ROLL")


def _point(value):
    return value.X / MM, value.Y / MM, value.Z / MM


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=EPS)


def _same_dimensions(actual, expected):
    return len(actual) == len(expected) and all(_near(a, b) for a, b in zip(actual, expected))


def _positive(value):
    return math.isfinite(value) and value > 0


def _developed_blank(rect, heights, thickness, radius, k_factor, holes=()):
    axis = EDGES[next(iter(heights))][0]
    allowance, setback = bend_development(thickness, radius, k_factor, 90)
    if rect[axis][1] - rect[axis][0] <= len(heights) * setback or any(height <= setback for height in heights.values()):
        raise CadError(NATIVE_ERROR, "Inventor sheet-metal bends exceed the available straight material")
    bounds = [list(pair) for pair in rect]
    bends = []
    for edge, height in heights.items():
        _, side = EDGES[edge]
        extension, inset = flange_development(height, allowance, setback)
        sign = 1 if side else -1
        bounds[axis][side] += sign * extension
        station = rect[axis][side] - sign * inset
        ends = tuple((station, v) if axis == 0 else (v, station) for v in rect[1 - axis])
        bends.append(("up", *ends))
    return DevelopedBlank(tuple(map(tuple, bounds)), tuple(holes), tuple(bends))


def _ends(edge):
    return _point(edge.StartVertex.Point), _point(edge.StopVertex.Point)


def _native_flat(flat, constants):
    face = flat.TopFace
    outside, holes = [], []
    for loop in _items(face.EdgeLoops):
        edges = list(_items(loop.Edges))
        if loop.IsOuterEdgeLoop:
            if outside or not edges or any(edge.GeometryType != constants.kLineSegmentCurve for edge in edges):
                raise CadError(NATIVE_ERROR, "Inventor flat pattern must have one straight-sided outer loop")
            outside = [_ends(edge) for edge in edges]
        elif len(edges) == 1 and edges[0].GeometryType == constants.kCircleCurve:
            holes.append(edges[0].Geometry)
        else:
            raise CadError(NATIVE_ERROR, "Inventor flat pattern lost a circular cutout")
    if not outside:
        raise CadError(NATIVE_ERROR, "Inventor flat pattern has no top-face outline")
    a, b = outside[0]
    length = math.dist(a, b)
    if not _positive(length):
        raise CadError(NATIVE_ERROR, "Inventor flat pattern has a degenerate boundary edge")
    ux, uy, uz = ((v - u) / length for u, v in zip(a, b))
    normal = face.Geometry.Normal
    sign = -1 if face.IsParamReversed else 1
    nx, ny, nz = (sign * normal.X, sign * normal.Y, sign * normal.Z)
    vx, vy, vz = (ny * uz - nz * uy, nz * ux - nx * uz, nx * uy - ny * ux)
    if not _near(math.hypot(vx, vy, vz), 1):
        raise CadError(NATIVE_ERROR, "Inventor blank edge and top face do not have a common plane")

    def in_plane(point):
        x, y, z = (value - start for value, start in zip(point, a))
        if not _near(x * nx + y * ny + z * nz, 0):
            raise CadError(NATIVE_ERROR, "Inventor blank geometry lies outside its top plane")
        return x * ux + y * uy + z * uz, x * vx + y * vy + z * vz

    bounds = rectangle_bounds([(in_plane(start), in_plane(end)) for start, end in outside], EPS)
    bends = []
    for direction, edge_type in (("up", constants.kBendUpFlatPatternEdge), ("down", constants.kBendDownFlatPatternEdge)):
        for edge in _items(flat.GetEdgesOfType(edge_type, True)):
            if edge.GeometryType != constants.kLineSegmentCurve:
                raise CadError(NATIVE_ERROR, "Inventor blank contains a curved bend centerline")
            start, end = _ends(edge)
            bends.append((direction, in_plane(start), in_plane(end)))
    return DevelopedBlank(bounds, tuple((*in_plane(_point(circle.Center)), 2 * circle.Radius / MM) for circle in holes), tuple(bends))


def _flat_rectangle(sketch):
    segments = list(_items(sketch.SketchLines))
    if len(segments) != 4:
        raise CadError(NATIVE_ERROR, "Inventor base face no longer has a four-edge rectangular sketch")
    vertices = [(_point(sketch.SketchToModelSpace(line.StartSketchPoint.Geometry)),
                 _point(sketch.SketchToModelSpace(line.EndSketchPoint.Geometry))) for line in segments]
    points = [point for edge in vertices for point in edge]
    bounds = [(min(p[i] for p in points), max(p[i] for p in points)) for i in range(2)]
    for a, b in vertices:
        if (not _near(a[2], 0) or not _near(b[2], 0)
                or sum(_near(a[i], b[i]) for i in range(2)) != 1
                or any(not any(_near(v, bound) for bound in limits) for p in (a, b) for v, limits in zip(p, bounds))):
            raise CadError(NATIVE_ERROR, "Inventor sheet-metal base profile is no longer rectangular in XY")
    return bounds


def _native_base_face(component, constants, thickness):
    faces = [face for face in _items(component.SurfaceBodies.Item(1).Faces)
             if face.SurfaceType == constants.kPlaneSurface
             and _near(face.Geometry.RootPoint.Z / MM, thickness) and _near(abs(face.Geometry.Normal.Z), 1)]
    if len(faces) != 1:
        raise CadError(NATIVE_ERROR, "Inventor could not identify the sheet-metal base face")
    return faces[0]


def _build_flange(adapter, component, bend, thickness):
    c = adapter.c
    edge_name = bend["edge"]
    midpoint = bend["edge_point"]
    face = _native_base_face(component, c, thickness)
    axis, _ = EDGES[edge_name]
    edges = []
    for edge in _items(face.Edges):
        if edge.GeometryType != c.kLineSegmentCurve:
            continue
        a, b = _ends(edge)
        if _near(a[axis], midpoint[axis]) and _near(b[axis], midpoint[axis]):
            edges.append(edge)
    if len(edges) != 1:
        raise CadError(NATIVE_ERROR, f"Inventor could not locate the full {edge_name} flange edge")
    selection = adapter.app.TransientObjects.CreateEdgeCollection()
    selection.Add(edges[0])
    features = component.Features.FlangeFeatures
    parameter = HEIGHT + edge_name
    definition = features.CreateDefinition(selection, c.kReferencePlaneThroughSelectedEdge, "90 deg",
                                           c.kInwardDirection, parameter)
    definition.FlangePlacementType = c.kInwardDirection
    definition.SetDistanceHeightExtent(parameter, c.kPositiveExtentDirection, c.kHeightDatumOuterOrtho)
    definition.BendRadius = RADIUS
    definition.ApplyAutoMitering = False
    features.Add(definition).Name = f"Flange_{edge_name}"


def build_sheet_metal(adapter, spec, part, out_dir):
    bends = part.bends
    names = {bend["edge"] for bend in bends}
    if (int(adapter.version) < 2025 or not part.profile or part.profile.shape != "rect"
            or part.profile.data.get("corner_radius") or not names or not names <= EDGES.keys()
            or len({EDGES[edge][0] for edge in names}) != 1 or len(names) != len(bends)
            or any(not _near(bend["angle"], 90) or bend["direction"] != "up" for bend in bends)
            or part.pockets or part.bosses or part.finishes or part.casting
            or any(not hole.plain_through_hole or hole.face not in {"top", "bottom"} or hole.at is not None for hole in part.holes)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor 2025+ sheet metal supports a rectangular base, one or two opposite "
                       "90-degree upward flanges, and plain through holes in the base")
    path = _destination(out_dir, spec.name, adapter.ext["part"])
    doc = adapter._new_document("sheet_metal")
    try:
        if str(doc.SubType).upper() != SUBTYPE:
            raise CadError(CAPABILITY_UNSUPPORTED, "Inventor requires a native sheet-metal IPT template")
        adapter._set_identity(doc, part.part_no, part.title)
        c, tg = adapter.c, adapter.app.TransientGeometry
        doc.UnitsOfMeasure.LengthUnits = c.kMillimeterLengthUnits
        cd = doc.ComponentDefinition
        user = cd.Parameters.UserParameters
        thickness, radius, k_factor = part.thickness, bends[0]["radius"], bends[0]["k_factor"]
        if not _positive(thickness) or not _positive(radius) or not 0 <= k_factor <= 1:
            raise CadError(NATIVE_ERROR, "Inventor sheet metal requires positive thickness and bend radius, and K in [0, 1]")
        user.AddByValue(THICKNESS, thickness * MM, "mm")
        user.AddByValue(RADIUS, radius * MM, "mm")
        cd.UseSheetMetalStyleThickness = False
        cd.Thickness.Expression = THICKNESS
        cd.UseSheetMetalStyleUnfoldMethod = False
        cd.UnfoldMethod = cd.UnfoldMethods.AddLinearUnfoldMethod("CADMCP_Unfold", str(k_factor))
        xy = cd.WorkPlanes.Item(3)
        base = cd.Sketches.Add(xy)
        base.Name = "CADMCP_SheetProfile"
        x0, x1, y0, y1 = part.profile.bbox2d
        base.SketchLines.AddAsTwoPointRectangle(tg.CreatePoint2d(x0 * MM, y0 * MM), tg.CreatePoint2d(x1 * MM, y1 * MM))
        faces = cd.Features.FaceFeatures
        definition = faces.CreateFaceFeatureDefinition(base.Profiles.AddForSolid())
        definition.Direction = c.kPositiveExtentDirection
        faces.Add(definition).Name = "Base"
        adapter._add_plain_holes(cd, xy, part.holes)
        for bend in bends:
            user.AddByValue(HEIGHT + bend["edge"], bend["length"] * MM, "mm")
            _build_flange(adapter, cd, bend, thickness)
        add_part_coordinate_systems(adapter, cd, part.references)
        adapter._update(doc)
        cd.Unfold2(_native_base_face(cd, c, thickness))
        cd.FlatPattern.ExitEdit()
        adapter._update(doc)
        measured = read_sheet_metal(adapter, doc)
        b = part.bbox
        if (not _same_dimensions(measured["bbox_bounds_mm"], (b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax))
                or not _same_dimensions(sorted(measured["flat_pattern_mm"]), sorted(part.flat_pattern))):
            raise CadError(NATIVE_ERROR, f"Inventor sheet metal differs from the folded or developed design: {measured}")
        adapter._save_as(doc, path)
        return BuildResult(path, _regen(), {"source": "cad", **measured})
    except CadError:
        raise
    except Exception as exc:
        raise CadError(NATIVE_ERROR, f"Inventor sheet-metal build failed for {path.name}: {exc}") from exc
    finally:
        doc.Close(True)


def read_sheet_metal(adapter, doc):
    cd, c = doc.ComponentDefinition, adapter.c
    values = {p.Name: p.Value / MM for p in _items(cd.Parameters.UserParameters)
              if p.Name in {THICKNESS, RADIUS} or p.Name.startswith((HEIGHT, "CADMCP_Dia_"))}
    heights = {name.removeprefix(HEIGHT): value for name, value in values.items() if name.startswith(HEIGHT)}
    if RADIUS not in values and not heights:
        return None
    thickness, radius = values.get(THICKNESS, 0), values.get(RADIUS, 0)
    if (str(doc.SubType).upper() != SUBTYPE or not heights or not heights.keys() <= EDGES.keys()
            or len({EDGES[edge][0] for edge in heights}) != 1
            or not all(_positive(value) for value in values.values()) or min(thickness, radius) <= 0
            or cd.UseSheetMetalStyleThickness or cd.Thickness.Expression.strip().casefold() != THICKNESS.casefold()
            or not _near(cd.Thickness.Value / MM, thickness) or not cd.HasFlatPattern or cd.SurfaceBodies.Count != 1):
        raise CadError(NATIVE_ERROR, "Inventor sheet metal lost its thickness, bend controls, or native flat pattern")
    method = cd.UnfoldMethod
    k_factor = float(method.kFactor)
    if cd.UseSheetMetalStyleUnfoldMethod or method.UnfoldMethodType != c.kLinearUnfoldMethod or not 0 <= k_factor <= 1:
        raise CadError(NATIVE_ERROR, "Inventor sheet metal requires its local linear unfold rule")
    faces, flanges = cd.Features.FaceFeatures, cd.Features.FlangeFeatures
    if faces.Count != 1 or flanges.Count != len(heights) or faces.Item(1).Suppressed:
        raise CadError(NATIVE_ERROR, "Inventor sheet metal lost its original native face or flanges")
    rect = _flat_rectangle(faces.Item(1).Definition.Profile.Parent)
    for edge, height in heights.items():
        feature = flanges.Item(f"Flange_{edge}")
        distance = feature.Definition.HeightExtent.Distance
        if feature.Suppressed or distance.Expression.strip().casefold() != (HEIGHT + edge).casefold() or not _near(
            distance.Value / MM, height
        ):
            raise CadError(NATIVE_ERROR, f"Inventor flange {edge} lost its native length parameter")
    solid = cd.SurfaceBodies.Item(1)
    radii = sorted(face.Geometry.Radius / MM for face in _items(solid.Faces)
                   if face.SurfaceType == c.kCylinderSurface
                   and _near(abs(getattr(face.Geometry.AxisVector, "XY"[1 - EDGES[next(iter(heights))][0]])), 1))
    if not _same_dimensions(radii, sorted([radius, radius + thickness] * len(heights))):
        raise CadError(NATIVE_ERROR, f"Inventor folded sheet has unexpected native bend surfaces: {radii}")
    folded = adapter._solid(doc, part=True, bounds=getattr(cd, "PreciseRangeBox", None))
    if not _same_dimensions(folded["bbox_bounds_mm"], (*rect[0], *rect[1], 0, max(heights.values()))):
        raise CadError(NATIVE_ERROR, "Inventor folded sheet does not match the outside flange dimensions")

    holes = []
    for feature in _items(cd.Features.HoleFeatures):
        parameter = _length_name(feature.Name)
        diameter = values.get(parameter, 0)
        native = feature.HoleDiameter
        if feature.Suppressed or native.Expression.strip().casefold() != parameter.casefold() or not _near(native.Value / MM, diameter):
            raise CadError(NATIVE_ERROR, f"Inventor sheet-metal hole {feature.Name} lost its native diameter control")
        holes.extend((*_point(point.Geometry3d)[:2], diameter) for point in _items(feature.HoleCenterPoints))
    expected = _developed_blank(rect, heights, thickness, radius, k_factor, holes)
    flat = cd.FlatPattern
    size = [flat.Length / MM, flat.Width / MM]
    if not _same_dimensions(sorted(size), sorted(expected.size)):
        raise CadError(NATIVE_ERROR, f"Inventor developed blank differs from the bend allowance: {size}, expected {expected.size}")
    measured = _native_flat(flat, c).aligned_to(expected, EPS)
    if measured is None:
        raise CadError(NATIVE_ERROR, "Inventor developed geometry has a mismatched outline, hole position, or bend line")
    circles = sorted(diameter for _, _, diameter in measured.holes)
    formed_developed = _developed_blank(rect, heights, thickness, radius, 0.5)
    volume = (math.prod(formed_developed.size) - sum(math.pi * diameter ** 2 / 4 for diameter in circles)) * thickness
    if not math.isclose(folded["volume_mm3"], volume, rel_tol=1e-6, abs_tol=0.02):
        raise CadError(NATIVE_ERROR, "Inventor folded sheet solid volume differs from the bend and through-cut geometry")
    return {**folded, "base_type": "sheet_metal", "flat_pattern_mm": size, "sheet_metal": {
        "thickness_mm": thickness, "bend_radius_mm": radius, "k_factor": k_factor, "flange_heights_mm": heights,
        "bend_count": len(measured.bends), "flat_hole_diameters_mm": circles, "developed_geometry": measured.report(),
    }}


def blank_from_report(report):
    geometry = report["sheet_metal"]["developed_geometry"]
    return DevelopedBlank(tuple(map(tuple, geometry["bounds_mm"])),
                          tuple((*row["center_mm"], row["diameter_mm"]) for row in geometry["holes"]),
                          tuple((row["direction"], *map(tuple, row["ends_mm"])) for row in geometry["bends"]))


def _dxf_blank(path):
    try:
        units, entities = read_ascii_dxf(path)
    except ValueError as exc:
        raise CadError(NATIVE_ERROR, f"Invalid Inventor flat-pattern DXF: {exc}") from exc
    if units not in (None, 0, 4):
        raise CadError(NATIVE_ERROR, "Inventor flat-pattern DXF declares non-millimeter insertion units")
    layers = {}
    for kind, fields in entities:
        layers.setdefault(fields.get("8", [""])[0], []).append((kind, fields))
    outlines = layers.get("CUT_OUTER", [])
    holes = layers.get("CUT_INNER", [])
    bends = [(direction, kind, fields) for direction in ("up", "down")
             for kind, fields in layers.get(f"BEND_{direction.upper()}", [])]
    if (len(outlines) != 1 or outlines[0][0] != "LWPOLYLINE"
            or any(kind != "LINE" for _, kind, _ in bends) or any(kind != "CIRCLE" for kind, _ in holes)):
        raise CadError(NATIVE_ERROR, "Inventor DXF is missing a cut outline, bend line or circular cutout")
    outline = outlines[0][1]
    hole_fields = [fields for _, fields in holes]
    bend_fields = [fields for _, _, fields in bends]

    def number(entity, group, default=None):
        values = entity.get(group, [default] if default is not None else [])
        if len(values) != 1:
            raise ValueError(f"Expected one DXF group {group}")
        value = float(values[0])
        if not math.isfinite(value):
            raise ValueError(f"Nonfinite DXF group {group}")
        return value

    try:
        vertices = list(zip(map(float, outline["10"]), map(float, outline["20"]), strict=True))
        flags = number(outline, "70", 0)
        if (number(outline, "90") != len(vertices) or not flags.is_integer() or not int(flags) & 1
                or any(not _near(float(value), 0) for value in outline.get("42", ()))):
            raise ValueError("Expected a closed DXF polyline with straight edges")
        bounds = rectangle_bounds(list(zip(vertices, vertices[1:] + vertices[:1])), EPS)
        elevation = number(outline, "38", 0)
        for fields in (outline, *hole_fields, *bend_fields):
            if not _same_dimensions([number(fields, code, default) for code, default in (("210", 0), ("220", 0), ("230", 1))],
                                    (0, 0, 1)):
                raise ValueError("Unsupported DXF extrusion direction")
        if (any(not _near(number(fields, "30", 0), elevation) for fields in (*hole_fields, *bend_fields))
                or any(not _near(number(fields, "31", 0), elevation) for fields in bend_fields)):
            raise ValueError("DXF cutouts and bend lines must be on the blank plane")
        circles = tuple((number(fields, "10"), number(fields, "20"), 2 * number(fields, "40")) for fields in hole_fields)
        lines = tuple((direction, (number(fields, "10"), number(fields, "20")), (number(fields, "11"), number(fields, "21")))
                      for direction, _, fields in bends)
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, f"Invalid Inventor flat-pattern DXF coordinates: {exc}") from exc
    return DevelopedBlank(bounds, circles, lines)


def export_flat_dxf(adapter, doc, out):
    report = read_sheet_metal(adapter, doc)
    if report is None:
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor DXF export requires a verified sheet-metal flat pattern")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".cadmcp-inventor-dxf-", dir=out.parent) as folder:
        temporary = Path(folder) / out.name
        doc.ComponentDefinition.DataIO.WriteDataToFile(FLAT_DXF, str(temporary.resolve()))
        if _dxf_blank(temporary).aligned_to(blank_from_report(report), EPS) is None:
            raise CadError(NATIVE_ERROR, "Inventor DXF outline, hole positions or bend lines differ from the native developed blank")
        temporary.replace(out)
    return out
