"""CATIA V5 Part Design and Drafting via Windows CAA Automation."""
from __future__ import annotations

import math
import re
import sys
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path, PureWindowsPath
from shutil import copyfile
from tempfile import TemporaryDirectory

from ...edit import check_edits
from ...errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID, TARGET_UNAVAILABLE, CadError
from ...rules import rectangular_through_hole_conflict
from ..base import BuildResult, CAPABILITIES, CadAdapter, published_export_files, require_cold_export
from .assembly import author_product, compile_placements, read_product, same_product, verify_placements
from .balloons import update_balloon_anchors, verify_balloon_targets
from .bom import compile_table, verify_membership, verify_table
from .clash import measure_clash
from .datum import ORIGIN_REFS, verify_origin
from .dimensioning import DRIVING, STOCK_DATUM, add_stock_constraints, compile_hole_dimensions, model_lengths, stock_constraint, verify_values
from .drawing import (BACKGROUND, VIEW_PREFIX, author_sheet, read_sheet, relocate_drawing, validate_plan, verify_packaged_drawing,
                      verify_part_layout, verify_refresh,
                      verify_revision_preserved, verify_sheet)
from .holes import HOLE_PREFIX, author_holes, move_hole, read_hole
from .revision import mark_review, stamp_revision, verify_revision


PLATE_PAD = "CADMCP_Plate"
PLATE_SKETCH = "CADMCP_Profile"
PAD_THICKNESS = f"{PLATE_PAD}.Thickness"
PLATE_SPANS = {"x": f"{PLATE_SKETCH}.Length", "y": f"{PLATE_SKETCH}.Width"}
RECTANGLE_EDGE = "CADMCP_Edge_"
HOLE_CONTROLS = ("X", "Y", "Diameter")
XY_AXIS = (0., 0., 0., 1., 0., 0., 0., 1., 0.)
LENGTH_TOLERANCE_MM = 1e-5
CAT_VB_SCRIPT_LANGUAGE = 0
STEP_SOLID = re.compile(rb"=\s*(?:MANIFOLD_SOLID_BREP|BREP_WITH_VOIDS)\s*\(", re.I)

# CATSafeArrayVariant output parameters are filled inside the native script engine.
# The function and its arguments are fixed by the adapter, with no spec text in the script.
GEOMETRY_READERS = """
Function SketchAxis(sketch)
    Dim coords(8)
    sketch.GetAbsoluteAxisData coords
    SketchAxis = coords
End Function

Function LineEnds(curveObject)
    Dim coords(3)
    curveObject.GetEndPoints coords
    LineEnds = coords
End Function

Function CircleCenter(circle)
    Dim coords(1)
    circle.GetCenter coords
    CircleCenter = coords
End Function

Function Plane(measurable)
    Dim coords(8)
    measurable.GetPlane coords
    Plane = coords
End Function

Function CurvePoints(measurable)
    Dim coords(8)
    measurable.GetPointsOnCurve coords
    CurvePoints = coords
End Function

Function HoleOrigin(hole)
    Dim coords(2)
    hole.GetOrigin coords
    HoleOrigin = coords
End Function

Function HoleDirection(hole)
    Dim coords(2)
    hole.GetDirection coords
    HoleDirection = coords
End Function

Function DimText(value)
    Dim prefix, suffix
    value.GetPSText 1, prefix, suffix
    DimText = Array(prefix, suffix)
End Function

Function DimExtensions(dimension)
    Dim first(5), second(5), lines
    Set lines = dimension.GetDimExtLine
    lines.GetGeomInfo 1, first
    lines.GetGeomInfo 2, second
    DimExtensions = Array(first(0), first(1), first(2), first(3), first(4), first(5), _
                          second(0), second(1), second(2), second(3), second(4), second(5))
End Function

Function LeaderHead(leader)
    Dim x, y
    leader.GetPoint 1, x, y
    LeaderHead = Array(x, y)
End Function

Function CenterOfGravity(inertia)
    Dim coords(2)
    inertia.GetCOGPosition coords
    CenterOfGravity = coords
End Function

Function ViewBounds(drawingView)
    Dim coords(3)
    drawingView.Size coords
    ViewBounds = coords
End Function

Function ViewAxes(behavior)
    Dim hx, hy, hz, vx, vy, vz
    behavior.GetProjectionPlane hx, hy, hz, vx, vy, vz
    ViewAxes = Array(hx, hy, hz, vx, vy, vz)
End Function

Function OccurrencePosition(position)
    Dim coords(11)
    position.GetComponents coords
    OccurrencePosition = coords
End Function
"""


def _items(collection):
    return (collection.Item(i) for i in range(1, collection.Count + 1))


def _close_to(actual, expected):
    return len(actual) == len(expected) and all(
        math.isclose(a, e, rel_tol=0, abs_tol=LENGTH_TOLERANCE_MM) for a, e in zip(actual, expected)
    )


def _corners(bounds):
    x0, x1, y0, y1, *_ = bounds
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _digest(path):
    if path.is_file():
        with path.open("rb") as source:
            return file_digest(source, "sha256").hexdigest()
    return None


def _destination(folder, name, extension):
    if (not name or name.endswith((".", " ")) or PureWindowsPath(name).is_reserved()
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)):
        raise CadError(SPEC_INVALID, f"Invalid CATIA document name: {name!r}")
    return folder / f"{name}{extension}"


def _regen(*errors):
    return {"status": "errors" if errors else "ok", "errors": list(errors), "warnings": []}


class CatiaAdapter(CadAdapter):
    cad = "catia"
    ext = {"part": ".CATPart", "assembly": ".CATProduct", "drawing": ".CATDrawing"}
    supports_broken_view = False
    supports_release_revision = True

    def __init__(self, version: str, *, visible: bool = True):
        if sys.platform != "win32":
            raise CadError(TARGET_UNAVAILABLE, "CATIA V5 Automation requires a Windows worker")
        try:
            from win32com.client.dynamic import Dispatch

            self.app = Dispatch("CATIA.Application")
            system = self.app.SystemConfiguration
            if int(system.Version) != 5 or str(system.Release) != version:
                raise ValueError(f"configured V5 R{version}, found V{system.Version} R{system.Release}")
            self.app.Visible = visible
        except Exception as exc:
            raise CadError(TARGET_UNAVAILABLE, f"Cannot initialize CATIA V5 R{version}: {exc}") from exc
        self.version = version

    def info(self):
        return {"cad": self.cad, "version": self.version, "adapter": "com"}

    def capabilities(self):
        supported = ("build_part.extrude", "build_assembly", "build_drawing", "open_existing", "set_parameters_existing",
                     "native_readback", "export.step", "export.pdf")
        return {**dict.fromkeys(CAPABILITIES, "none"), **dict.fromkeys(supported, "partial"),
                "interference.dmu_clash": "partial"}

    def _kind(self, path):
        return next((kind for kind, extension in self.ext.items() if path.suffix.casefold() == extension.casefold()), None)

    def file_version(self, path: Path):
        if self._kind(path) is not None and path.is_file():
            return self.cad, None
        return None

    @contextmanager
    def _operation(self, action):
        try:
            alerts = self.app.DisplayFileAlerts
            self.app.DisplayFileAlerts = False
            try:
                yield
            finally:
                self.app.DisplayFileAlerts = alerts
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"CATIA could not {action}: {exc}") from exc

    def _loaded(self):
        files = ((doc.FullName, doc) for doc in _items(self.app.Documents))
        return {Path(name).resolve(): doc for name, doc in files if name and Path(name).is_absolute()}

    def _loaded_paths(self):
        return set(self._loaded())

    def _close_linked(self, before):
        for kind in ("assembly", "part"):
            for path, doc in reversed(tuple(self._loaded().items())):
                if path not in before and self._kind(path) == kind:
                    try:
                        doc.Close()
                    except Exception:
                        if path in self._loaded_paths():
                            raise

    @contextmanager
    def _cold_document(self, path, kind):
        path = path.resolve()
        if self._kind(path) != kind or not self.file_version(path):
            raise CadError(CAPABILITY_UNSUPPORTED, f"CATIA V5 adapter requires a saved {kind}: {path}")
        before = self._loaded_paths()
        require_cold_export(before, {path})
        doc = None
        try:
            doc = self.app.Documents.Open(str(path))
            actual = Path(doc.FullName).resolve()
            if actual != path:
                raise CadError(NATIVE_ERROR, f"CATIA opened {actual} instead of {path}")
            yield doc
        finally:
            try:
                if doc is None:
                    doc = self._loaded().get(path)
                if doc is not None and Path(doc.FullName).resolve() not in before:
                    doc.Close()
            finally:
                if kind in {"drawing", "assembly"}:
                    self._close_linked(before)

    def _cold_part(self, path):
        return self._cold_document(path, "part")

    @contextmanager
    def _copy_for_update(self, path):
        with self._operation(f"check {path} before staging"):
            require_cold_export(self._loaded_paths(), {path})
        before = _digest(path)
        with TemporaryDirectory(prefix="catia-update-", dir=path.parent) as directory:
            staged = Path(directory) / path.name
            copyfile(path, staged)
            if _digest(staged) != before:
                raise CadError(NATIVE_ERROR, f"CATIA source changed while copying {path}")
            yield staged
            with self._operation(f"check {path} before replacement"):
                require_cold_export(self._loaded_paths(), {path})
            if _digest(path) != before:
                raise CadError(NATIVE_ERROR, f"CATIA source changed before replacement: {path}")
            staged.replace(path)

    def _array(self, reader, obj):
        measured = self.app.SystemService.Evaluate(GEOMETRY_READERS, CAT_VB_SCRIPT_LANGUAGE, reader, [obj])
        values = tuple(float(value) for value in measured)
        if not all(math.isfinite(value) for value in values):
            raise CadError(NATIVE_ERROR, f"CATIA returned non-finite geometry for {reader}")
        return values

    def _dim_text(self, value):
        text = self.app.SystemService.Evaluate(GEOMETRY_READERS, CAT_VB_SCRIPT_LANGUAGE, "DimText", [value])
        return tuple(str(item) for item in text)

    @staticmethod
    def _plate_input(spec, resolved):
        profile = resolved.profile
        if (resolved.base_type != "extrude" or not profile or profile.shape != "rect" or profile.data.get("corner_radius")
                or resolved.gear or resolved.casting or any(f.feature != "hole" for f in spec.features)):
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 currently supports rectangular extruded plates")
        if spec.references:
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 does not yet author custom reference geometry")
        bbox = resolved.bbox
        bounds = (bbox.xmin, bbox.xmax, bbox.ymin, bbox.ymax, bbox.zmin, bbox.zmax)
        if bounds[4] != 0 or bounds[5] <= 0:
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 plate must extrude from XY along positive Z")
        holes = []
        for h in resolved.holes:
            if not h.plain_through_hole or h.face not in {"top", "bottom"} or h.at is not None or h.slot:
                raise CadError(CAPABILITY_UNSUPPORTED, f"CATIA V5 requires a normal round through hole: {h.name}")
            holes.extend((f"{h.name}[{inst.index}]", inst.xyz[:2], h.drill, h.face) for inst in h.instances)
        if conflict := rectangular_through_hole_conflict(bounds, [row[:3] for row in holes]):
            raise CadError(SPEC_INVALID, conflict)
        return bounds, holes

    def _author_plate(self, doc, bounds, holes):
        part = doc.Part
        body = part.MainBody
        part.InWorkObject = body
        sketch = body.Sketches.Add(part.OriginElements.PlaneXY)
        sketch.Name = PLATE_SKETCH
        sketch.SetAbsoluteAxisData(XY_AXIS)
        factory = sketch.OpenEdition()
        try:
            corners = _corners(bounds)
            points = [factory.CreatePoint(*corner) for corner in corners]
            points[0].Name = STOCK_DATUM
            lines = []
            for index, start in enumerate(corners):
                end = (index + 1) % 4
                line = factory.CreateLine(*start, *corners[end])
                line.StartPoint = points[index]
                line.EndPoint = points[end]
                line.Name = f"{RECTANGLE_EDGE}{index + 1}"
                lines.append(line)
            add_stock_constraints(part, sketch, lines, points[0], bounds)
        finally:
            sketch.CloseEdition()
        part.Update()
        pad = part.ShapeFactory.AddNewPad(sketch, bounds[5])
        pad.Name = PLATE_PAD
        part.Update()
        if not part.IsUpToDate(pad) or part.IsInactive(pad):
            raise CadError(NATIVE_ERROR, "CATIA could not regenerate the new plate pad")
        author_holes(self._array, doc, pad, holes, bounds)

    def _plate_geometry(self, part, pad, features, volume, inertia):
        sketch = pad.Sketch
        if (sketch.Name != PLATE_SKETCH or not part.IsUpToDate(pad) or part.IsInactive(pad)
                or not _close_to(self._array("SketchAxis", sketch), XY_AXIS)):
            raise CadError(NATIVE_ERROR, "CATIA plate pad or its XY profile is invalid")
        edges, holes = [], []
        for item in _items(sketch.GeometricElements):
            if item.Name.startswith(RECTANGLE_EDGE):
                coords = self._array("LineEnds", item)
                if len(coords) != 4:
                    raise CadError(NATIVE_ERROR, "CATIA returned invalid sketch line endpoints")
                edges.append(tuple(sorted((coords[:2], coords[2:]))))
            elif item.Name.startswith(HOLE_PREFIX):
                center = self._array("CircleCenter", item)
                diameter = 2 * float(item.Radius)
                if len(center) != 2 or not math.isfinite(diameter) or diameter <= 0:
                    raise CadError(NATIVE_ERROR, "CATIA returned invalid sketch circle geometry")
                holes.append((item.Name, center, diameter))
        if len(edges) != 4:
            raise CadError(NATIVE_ERROR, "CATIA profile does not contain four plate edges")
        points = [point for edge in edges for point in edge]
        xs, ys = zip(*points)
        thickness = float(pad.FirstLimit.Dimension.Value)
        bounds = [min(xs), max(xs), min(ys), max(ys), 0., thickness]
        size = [bounds[1] - bounds[0], bounds[3] - bounds[2], thickness]
        if not all(math.isfinite(value) and value > 0 for value in size):
            raise CadError(NATIVE_ERROR, "CATIA plate has a non-positive size")
        corners = _corners(bounds)
        expected = sorted(tuple(sorted((start, corners[(i + 1) % 4]))) for i, start in enumerate(corners))
        if not all(_close_to((*a, *b), (*c, *d)) for (a, b), (c, d) in zip(sorted(edges), expected)):
            raise CadError(NATIVE_ERROR, "CATIA plate edges do not form the expected rectangle")
        native = {}
        for name, feature in features.items():
            if name.startswith(HOLE_PREFIX):
                read = read_hole(self._array, part, feature, bounds)
                native[name] = read
                holes.append((name, read["center_mm"], read["diameter_mm"]))
        if len(holes) != len({name for name, _, _ in holes}):
            raise CadError(NATIVE_ERROR, "CATIA plate contains ambiguous hole names")
        if conflict := rectangular_through_hole_conflict(bounds, holes):
            raise CadError(NATIVE_ERROR, conflict)
        area = size[0] * size[1] - sum(math.pi * (d / 2)**2 for _, _, d in holes)
        if not math.isclose(volume, area * thickness, rel_tol=5e-6, abs_tol=1e-4):
            raise CadError(NATIVE_ERROR, "CATIA solid volume disagrees with the pad and profile readback")
        cog = self._array("CenterOfGravity", inertia)
        if len(cog) != 3 or not _close_to([cog[2] * 1e3], [thickness / 2]):
            raise CadError(NATIVE_ERROR, "CATIA solid centroid disagrees with the positive-Z pad")
        holes.sort()
        return {"bbox_mm": size, "bounds_mm": bounds, "through_hole_count": len(holes),
                "hole_names": [name for name, _, _ in holes],
                "holes": [{"center_mm": list(center), "diameter_mm": diameter}
                          for _, center, diameter in holes], "hole_features": native}

    def _measure(self, doc):
        part = doc.Part
        shapes = {shape.Name: shape for shape in _items(part.MainBody.Shapes)}
        inertia = doc.Product.GetTechnologicalObject("Inertia")
        # Uniform unit density makes the reported mass numerically equal to geometric volume in m³.
        inertia.Density = 1.
        volume = float(inertia.Mass) * 1e9
        if not math.isfinite(volume) or volume <= 0:
            raise CadError(NATIVE_ERROR, "CATIA Part Design returned no positive solid volume")
        result = {"kind": "part", "part_no": str(doc.Product.PartNumber), "features": list(shapes), "volume_mm3": volume}
        if PLATE_PAD in shapes:
            pad = shapes[PLATE_PAD]
            result.update(self._plate_geometry(part, pad, shapes, volume, inertia))
            if shapes.keys() == {PLATE_PAD, *result["hole_features"]}:
                targets, anchored = model_lengths(self._array, part, pad, result, RECTANGLE_EDGE)
                result.update(dimension_targets_mm=targets, anchored_profile=anchored)
        return result

    def _inspect_part(self, doc):
        result = self._measure(doc)
        part = doc.Part
        features = [{"name": feature.Name, "suppressed": bool(part.IsInactive(feature))}
                    for feature in _items(part.MainBody.Shapes)]
        dimensions = []
        if "bounds_mm" in result:
            pad = part.MainBody.Shapes.Item(PLATE_PAD)
            depth = pad.FirstLimit.Dimension
            dimensions.append({"name": PAD_THICKNESS, "unit": "mm", "value": result["bbox_mm"][2],
                               "driven": bool(depth.ReadOnly or depth.OptionalRelation is not None)})
            if result.get("anchored_profile"):
                for axis, name in PLATE_SPANS.items():
                    control = stock_constraint(pad, axis)
                    parameter = control.Dimension
                    dimensions.append({"name": name, "unit": "mm", "value": result["dimension_targets_mm"][f"overall_{axis}"],
                                       "driven": bool(int(control.Mode) != DRIVING or parameter.ReadOnly
                                                      or parameter.OptionalRelation is not None)})
            for name, hole in zip(result["hole_names"], result["holes"], strict=True):
                values = (*hole["center_mm"], hole["diameter_mm"])
                if name not in result["hole_features"]:
                    features.append({"name": name, "suppressed": False})
                for control, value in zip(HOLE_CONTROLS, values, strict=True):
                    row = {"name": f"{name}.{control}", "unit": "mm", "value": value}
                    if control in {"X", "Y"}:
                        row["kind"] = "signed"
                        if control.lower() in result["hole_features"].get(name, {}).get("driven_axes", ()):
                            row["driven"] = True
                    elif name in result["hole_features"]:
                        parameter = part.MainBody.Shapes.Item(name).Diameter
                        row["driven"] = bool(parameter.ReadOnly or parameter.OptionalRelation is not None)
                    dimensions.append(row)
        return {**result, "name": Path(doc.FullName).stem, "source": "cad", "features": features, "dimensions": dimensions}

    def inspect(self, path: Path):
        if self._kind(path) != "part":
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA native dimension inspection supports CATPart")
        with self._operation(f"inspect {path}"), self._cold_part(path) as doc:
            return self._inspect_part(doc)

    @staticmethod
    def _verify_edit(info, before, expected, bounds):
        dimensions = {row["name"]: row["value"] for row in info["dimensions"]}
        if (dimensions.keys() != expected.keys()
                or not _close_to([dimensions[name] for name in expected], list(expected.values()))
                or info["features"] != before["features"]
                or {name: (hole["face"], "offsets_mm" in hole) for name, hole in info["hole_features"].items()}
                != {name: (hole["face"], "offsets_mm" in hole) for name, hole in before["hole_features"].items()}
                or not _close_to(info.get("bounds_mm", []), bounds)):
            raise CadError(NATIVE_ERROR, "CATIA native update did not preserve the requested plate geometry")

    def _edit_plate(self, doc, before, updates, expected, bounds):
        part = doc.Part
        pad = part.MainBody.Shapes.Item(PLATE_PAD)
        grow, shrink = [], []
        for axis, name in PLATE_SPANS.items():
            if name in updates:
                parameter = stock_constraint(pad, axis).Dimension
                changes = grow if updates[name] > parameter.Value else shrink
                changes.append((parameter, updates[name]))
        for parameter, value in grow:
            parameter.Value = value
        if PAD_THICKNESS in updates:
            pad.FirstLimit.Dimension.Value = updates[PAD_THICKNESS]
        if grow or PAD_THICKNESS in updates:
            part.Update()
        circles = {name.rsplit(".", 1)[0] for name in updates if name.startswith(HOLE_PREFIX)}
        legacy = circles - before["hole_features"].keys()
        if legacy:
            sketch = pad.Sketch
            sketch.OpenEdition()
            try:
                for name in before["hole_names"]:
                    if name in legacy:
                        x, y, diameter = (expected[f"{name}.{control}"] for control in HOLE_CONTROLS)
                        sketch.GeometricElements.Item(name).SetData(x, y, diameter / 2)
                sketch.Evaluate()
            finally:
                sketch.CloseEdition()
        for name, info in before["hole_features"].items():
            if name not in circles:
                continue
            hole = part.MainBody.Shapes.Item(name)
            if f"{name}.Diameter" in updates:
                hole.Diameter.Value = updates[f"{name}.Diameter"]
            if f"{name}.X" in updates or f"{name}.Y" in updates:
                z = expected[PAD_THICKNESS] if info["face"] == "top" else 0.
                move_hole(hole, expected[f"{name}.X"], expected[f"{name}.Y"], z, bounds)
        for parameter, value in shrink:
            parameter.Value = value
        part.Update()

    def apply_edits(self, path, edits):
        if self._kind(path) != "part" or any(edit.op != "set_dimension" for edit in edits):
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 edits support generated plate dimensions")
        path = path.resolve()
        try:
            with self._copy_for_update(path) as staged, self._operation(f"edit {path}"):
                with self._cold_part(staged) as doc:
                    before = self._inspect_part(doc)
                    if "bounds_mm" not in before:
                        raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 edits require a generated rectangular CATPart")
                    updates = {edit.name: edit.value for edit in edits}
                    invalid = [finding["message"] for finding in check_edits(before, edits) if finding["severity"] == "error"]
                    if invalid or not all(math.isfinite(value) for value in updates.values()):
                        raise CadError(SPEC_INVALID, "。".join(invalid) or "CATIA dimension values must be finite")
                    expected = {**{row["name"]: row["value"] for row in before["dimensions"]}, **updates}
                    bounds = before["bounds_mm"].copy()
                    bounds[5] = expected[PAD_THICKNESS]
                    for i, name in enumerate(PLATE_SPANS.values()):
                        if name in updates:
                            bounds[2 * i + 1] = bounds[2 * i] + expected[name]
                    holes = [(name, (expected[f"{name}.X"], expected[f"{name}.Y"]), expected[f"{name}.Diameter"])
                             for name in before["hole_names"]]
                    if conflict := rectangular_through_hole_conflict(bounds, holes):
                        raise CadError(SPEC_INVALID, conflict)
                    self._edit_plate(doc, before, updates, expected, bounds)
                    self._verify_edit(self._inspect_part(doc), before, expected, bounds)
                    doc.Save()
                with self._cold_part(staged) as saved:
                    after = self._inspect_part(saved)
                    self._verify_edit(after, before, expected, bounds)
            return {"regen": _regen(), "after": after, "native_file": str(path)}
        except (CadError, OSError) as exc:
            return {"regen": _regen(exc.message if isinstance(exc, CadError) else str(exc)), "after": None}

    def build_part(self, spec, resolved, out_dir: Path) -> BuildResult:
        bounds, holes = self._plate_input(spec, resolved)
        name = spec.name
        destination = _destination(out_dir, name, self.ext["part"])
        with self._operation(f"build {name}"):
            require_cold_export(self._loaded_paths(), {destination.resolve()})
            prior = _digest(destination)
            out_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="catia-", dir=out_dir) as tmp:
                staged = Path(tmp) / destination.name
                doc = self.app.Documents.Add("Part")
                try:
                    doc.Product.PartNumber = spec.part_no or name
                    doc.Product.Nomenclature = spec.title
                    self._author_plate(doc, bounds, holes)
                    doc.SaveAs(str(staged.resolve()))
                finally:
                    doc.Close()
                with self._cold_part(staged) as reopened:
                    measured = self._measure(reopened)
                if not measured.get("anchored_profile"):
                    raise CadError(NATIVE_ERROR, "CATIA saved plate lost its native stock datum and profile constraints")
                expected_holes = [(*center, diameter) for _, center, diameter, _ in holes]
                actual_holes = [(*h["center_mm"], h["diameter_mm"]) for h in measured.get("holes", [])]
                if (measured["part_no"] != (spec.part_no or name)
                        or not _close_to(measured.get("bounds_mm", []), bounds) or len(actual_holes) != len(expected_holes)
                        or not all(_close_to(a, e) for a, e in zip(actual_holes, expected_holes))
                        or [row["face"] for row in measured["hole_features"].values()] != [row[3] for row in holes]):
                    raise CadError(NATIVE_ERROR, "CATIA saved plate does not match the specified bounds or hole geometry")
                if _digest(destination) != prior:
                    raise CadError(NATIVE_ERROR, f"CATIA destination changed while building: {destination}")
                staged.replace(destination)
        return BuildResult(destination, _regen(), measured)

    def build_assembly(self, spec, resolved, out_dir, component_files):
        destination = _destination(out_dir, spec.name, self.ext["assembly"]).resolve()
        placements = compile_placements(resolved, component_files, destination)
        with self._operation(f"build assembly {spec.name}"):
            loaded = self._loaded_paths()
            sources = {path for path, _ in placements.values()}
            require_cold_export(loaded, {destination, *sources})
            part_numbers = {(spec.part_no or spec.name).strip().casefold(): destination}
            for path in sorted(sources):
                if self._kind(path) == "assembly":
                    child = self.read_native(path)
                    sources.update(Path(link) for link in child["package_files"])
                    part_no = child["part_no"]
                else:
                    with self._cold_part(path) as part:
                        part_no = str(part.Product.PartNumber)
                if other := part_numbers.get(part_no.strip().casefold()):
                    raise CadError(SPEC_INVALID, f"CATIA part number {part_no!r} is shared by {other.name} and {path.name}")
                part_numbers[part_no.strip().casefold()] = path
            require_cold_export(loaded, {destination, *sources})
            prior, digests = _digest(destination), {path: _digest(path) for path in sources}
            out_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="catia-product-", dir=out_dir) as tmp:
                staged = Path(tmp) / destination.name
                doc = self.app.Documents.Add("Product")
                try:
                    author_product(doc, spec, placements)
                    doc.SaveAs(str(staged.resolve()))
                finally:
                    doc.Close()
                    self._close_linked(loaded)
                with self._cold_document(staged, "assembly") as reopened:
                    report = self._assembly_report(destination, reopened, loaded)
                verify_placements(report, placements)
                if report["part_no"] != (spec.part_no or spec.name):
                    raise CadError(NATIVE_ERROR, "CATIA saved assembly did not retain its part number")
                if {Path(path) for path in report["package_files"]} != sources:
                    raise CadError(NATIVE_ERROR, "CATIA saved assembly resolved a different dependency tree")
                if _digest(destination) != prior or any(_digest(path) != digest for path, digest in digests.items()):
                    raise CadError(NATIVE_ERROR, "CATIA assembly or a source changed during generation")
                require_cold_export(self._loaded_paths(), {destination})
                staged.replace(destination)
        report["reference_graph"][str(destination)] = report["reference_graph"].pop(str(staged.resolve()))
        return BuildResult(destination, _regen(), report)

    def build_drawing(self, plan, model_file, out_dir, model):
        validate_plan(plan)
        source = model_file.resolve()
        destination = _destination(out_dir, plan.name or f"{plan.model}_DRW", self.ext["drawing"])
        source_kind = self._kind(source)
        if source_kind != plan.model_kind or source.parent != destination.resolve().parent:
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA review drawings require the specified native model in the work directory")
        with self._operation(f"build drawing {destination.name}"):
            loaded = self._loaded_paths()
            require_cold_export(loaded, {destination.resolve()})
            prior = _digest(destination)
            out_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="catia-drawing-", dir=out_dir) as tmp:
                staged = Path(tmp) / destination.name
                with self._cold_document(source, source_kind) as model_doc:
                    native = self._document_report(source, source_kind, model_doc, loaded)
                    box = model.bbox
                    expected = (box.xmin, box.xmax, box.ymin, box.ymax, box.zmin, box.zmax)
                    bounds = native.get("bbox_bounds_mm" if source_kind == "assembly" else "bounds_mm", [])
                    if not _close_to(bounds, expected):
                        raise CadError(NATIVE_ERROR, "CATIA drawing model geometry differs from the planned drawing bounds")
                    package = {source, *(Path(file) for file in native.get("package_files", ()))}
                    digests = {file: _digest(file) for file in package}
                    table = compile_table(plan, native)
                    hole_features = native.get("hole_features", {})
                    hole_dims = compile_hole_dimensions(plan, model, hole_features) if hole_features else {}
                    drawing = self.app.Documents.Add("Drawing")
                    try:
                        dimensions, origin, balloons = author_sheet(
                            self._array, drawing, model_doc, plan, bounds, table=table,
                            dimensions=native.get("dimension_targets_mm", {}), hole_dims=hole_dims,
                            hole_features=hole_features, assembly=native if source_kind == "assembly" else None)
                        drawing.SaveAs(str(staged.resolve()))
                    finally:
                        drawing.Close()
                with self._cold_document(staged, "drawing") as reopened:
                    report = self._drawing_report(destination, reopened, loaded)
                verify_sheet(plan, source, bounds, dimensions, origin, balloons, report)
                verify_table(table, report["bom"])
                if {Path(file) for file in report["model_package_files"]} != package:
                    raise CadError(NATIVE_ERROR, "CATIA saved drawing resolved a different model package")
                if _digest(destination) != prior or any(_digest(file) != digest for file, digest in digests.items()):
                    raise CadError(NATIVE_ERROR, "CATIA drawing or its source changed during generation")
                staged.replace(destination)
        rendered = {"views": list(report["views"]), "dim_refs": [row["ref"] for row in report["associative_dimensions"]],
                    "hole_table_rows": [], "balloon_items": [row["item"] for row in report["balloons"]]}
        if report["coordinate_origin"]:
            rendered["dim_refs"].extend(ORIGIN_REFS)
        if report["bom"] is not None:
            part_numbers = {str(row["item"]): row["part_no"] for row in plan.bom}
            rendered["bom_rows"] = [[item, part_numbers[item], qty] for item, _, _, qty, _ in report["bom"]["cells"][1:]]
        if plan.model_kind == "assembly" and not (plan.dims or plan.balloons):
            rendered["operation_failures"] = [{"op": "release_annotations", "error": "审阅图缺少生产所需的原生关联标注"}]
        return BuildResult(destination, {"status": "warnings", "errors": [],
                                         "warnings": ["CATIA drawing is available for review only"]},
                           report, {"rendered": rendered})

    def _drawing_report(self, path, doc, loaded, *, check_values=True, reanchor_balloons=False):
        report = read_sheet(self, doc)
        source = Path(report["references"][0])
        if source.parent != path.resolve().parent:
            raise CadError(NATIVE_ERROR, f"CATIA drawing resolved a model outside its directory: {source}")
        require_cold_export(loaded, {source})
        package = {str(source)}
        if self._kind(source) == "assembly":
            product = self._loaded().get(source)
            if product is None:
                raise CadError(NATIVE_ERROR, f"CATIA drawing did not load its assembly from disk: {source}")
            native = self._assembly_report(source, product, loaded)
            verify_membership(report["bom"], native)
            if report["balloons"] and reanchor_balloons:
                update_balloon_anchors(doc.Sheets.Item(1), VIEW_PREFIX, report, native)
                report["balloons"] = read_sheet(self, doc)["balloons"]
            if check_values:
                verify_balloon_targets(report, native)
            package.update(native["package_files"])
        elif report["bom"] is not None or report["balloons"]:
            raise CadError(NATIVE_ERROR, "CATIA assembly annotations are attached to a part drawing")
        if check_values and (report["associative_dimensions"] or report["coordinate_origin"]):
            model = self._loaded().get(source)
            if model is None or self._kind(source) != "part":
                raise CadError(NATIVE_ERROR, "CATIA drawing dimensions could not resolve their native plate")
            native = self._measure(model)
            verify_values(report["associative_dimensions"], native.get("dimension_targets_mm", {}), native.get("hole_features", {}))
            if native.get("anchored_profile"):
                verify_part_layout(report, native["bounds_mm"])
            if origin := report["coordinate_origin"]:
                if "bounds_mm" not in native:
                    raise CadError(NATIVE_ERROR, "CATIA coordinate origin requires the native plate outline")
                verify_origin(origin, report["views"][origin["view"]], native["bounds_mm"], report["size_mm"])
        report["model_package_files"] = sorted(package)
        return report

    def _assembly_report(self, path, doc, loaded):
        report = read_product(self, doc, path.resolve().parent)
        require_cold_export(loaded, {Path(file) for file in report["package_files"]})
        return report

    def measure_interference(self, path: Path):
        if self._kind(path) != "assembly":
            return None
        path = path.resolve()
        with self._operation(f"check DMU clashes in {path}"):
            loaded = self._loaded_paths()
            digests = {path: _digest(path)}
            with self._cold_document(path, "assembly") as doc:
                report = self._assembly_report(path, doc, loaded)
                digests.update({Path(file): _digest(Path(file)) for file in report["package_files"]})
                outcome = measure_clash(self, report)
            if any(_digest(file) != digest for file, digest in digests.items()):
                raise CadError(NATIVE_ERROR, "CATIA assembly package changed during clash analysis")
            return outcome

    def _document_report(self, path, kind, doc, loaded):
        if kind == "drawing":
            return self._drawing_report(path, doc, loaded)
        if kind == "assembly":
            return self._assembly_report(path, doc, loaded)
        return self._measure(doc)

    def references(self, path):
        if self._kind(path) in {"assembly", "drawing"}:
            return self.read_native(path)["references"]
        return None

    def prepare_release(self, staged, work, destination, source_paths):
        return self._prepare_release(staged, work)

    def prepare_release_with_stamps(self, staged, work, destination, source_paths, stamp):
        return self._prepare_release(staged, work, stamp)

    def _prepare_release(self, staged, work, stamp=None):
        staged, work = staged.resolve(), work.resolve()
        drawings = self.native_documents(staged, ("drawing",))
        if drawings and stamp is None:
            raise CadError(CHECKS_NOT_PASSED, "CATIA drawing release requires a registered drawing and a current revision stamp")
        manifest = {}
        for candidate in self.native_documents(staged, ("assembly",)):
            rel = candidate.relative_to(staged)
            original = self.read_native(work / rel)
            archived = self.read_native(candidate)
            refs = {Path(file).relative_to(work.resolve()) for file in original["references"]}
            if ({Path(file).resolve() for file in archived["references"]} != {(staged / ref).resolve() for ref in refs}
                    or not same_product(original, archived, work.resolve(), staged.resolve())):
                raise CadError(NATIVE_ERROR, f"CATIA release did not retain the complete assembly package for {rel}")
            manifest[rel.as_posix()] = {"rewritten": 0, "internal": sorted(ref.as_posix() for ref in refs), "external": []}
        old_revisions = {}
        for candidate in drawings:
            rel = candidate.relative_to(staged)
            original = self.read_native(work / rel)
            archived = self.read_native(candidate)
            verify_packaged_drawing(original, archived, work, staged)
            old_revisions[candidate] = original["revision"]
            refs = sorted(Path(file).relative_to(staged).as_posix() for file in archived["references"])
            manifest[rel.as_posix()] = {"rewritten": 0, "internal": refs, "external": []}
        if stamp is not None:
            stamp(manifest)
        if drawings:
            self._verify_relocated_drawings(staged, old_revisions)
        return manifest

    def _verify_relocated_drawings(self, staged, old_revisions):
        with TemporaryDirectory(prefix="catia-release-check-", dir=staged.parent) as directory:
            moved = Path(directory).resolve()
            for path, previous_revision in old_revisions.items():
                saved = self.read_native(path)
                revision = saved["revision"]
                if revision is None or (previous_revision and revision["number"] == previous_revision["number"]):
                    raise CadError(CHECKS_NOT_PASSED, f"CATIA did not apply a new native revision for {path.name}")
                for src in [path, *map(Path, saved["model_package_files"])]:
                    dst = moved / src.relative_to(staged)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    copyfile(src, dst)
                reopened = self.read_native(moved / path.relative_to(staged))
                verify_packaged_drawing(saved, reopened, staged, moved)

    def stamp_release_drawing(self, path, plan, references):
        if plan.model_kind != "part" or len(references) != 1 or any(self._kind(ref) != "part" for ref in references):
            raise CadError(CHECKS_NOT_PASSED, "CATIA production release supports checked plate drawings")
        with self._operation(f"stamp CATIA revision on {path}"):
            loaded = self._loaded_paths()
            with self._cold_document(path, "drawing") as doc:
                before = self._drawing_report(path, doc, loaded)
                if {Path(ref) for ref in before["references"]} != references or before["dangling"]:
                    raise CadError(NATIVE_ERROR, "CATIA release sheet has wrong references or dangling dimensions")
                master = self._loaded()[next(iter(references))]
                self._check_release_dimensions(plan, before, self._measure(master))
                sheet = doc.Sheets.Item(1)
                background = next(view for view in _items(sheet.Views) if int(view.ViewType) == BACKGROUND)
                stamp_revision(doc, background, plan)
                stamped = self._drawing_report(path, doc, loaded)
                verify_revision(plan, stamped["revision"])
                verify_revision_preserved(before, stamped)
                doc.Save()
            saved = self.read_native(path)
            verify_revision(plan, saved["revision"])
            verify_refresh(stamped, saved, same_bounds=True)
            self.export(path, "pdf", path.with_suffix(".pdf"))

    @staticmethod
    def _check_release_dimensions(plan, drawing, master):
        dims = drawing["associative_dimensions"]
        refs = {row["ref"] for row in dims}
        if drawing["coordinate_origin"]:
            refs.update(ORIGIN_REFS)
        features = set(master.get("hole_names", ()))
        coverage = {kind: set() for kind in ("x", "y", "diameter")}
        for row in dims:
            if "hole_features" in row:
                coverage[row.get("axis", "diameter")].update(row["hole_features"])
        required = {dim.ref for dim in plan.dims} | {"overall_x", "overall_y", "overall_z"}
        if (not required <= refs or not master.get("dimension_targets_mm")
                or features and (not drawing["coordinate_origin"] or any(items != features for items in coverage.values()))):
            raise CadError(CHECKS_NOT_PASSED, "CATIA release sheet lacks verified plate or hole dimensions",
                           hint=f"missing={sorted(required - refs)}")

    def open(self, path: Path, readonly: bool):
        if not readonly:
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 gateway opens existing documents in read-only mode")
        return self.read_native(path)

    def read_native(self, path: Path):
        kind = self._kind(path)
        with self._operation(f"read {path}"):
            loaded = self._loaded_paths()
            with self._cold_document(path, kind) as doc:
                report = self._document_report(path, kind, doc, loaded)
        return {"file": str(path.resolve()), "source": "cad", **report}

    def regenerate(self, path: Path):
        kind = self._kind(path)
        with self._operation(f"update {path}"):
            loaded = self._loaded_paths()
            with self._cold_document(path, kind) as doc:
                if kind == "drawing":
                    self._drawing_report(path, doc, loaded, check_values=False)
                    doc.Sheets.Item(1).ForceUpdate()
                elif kind == "assembly":
                    self._assembly_report(path, doc, loaded)
                    doc.Product.Update()
                else:
                    doc.Part.Update()
                measured = (self._drawing_report(path, doc, loaded, reanchor_balloons=True) if kind == "drawing"
                            else self._document_report(path, kind, doc, loaded))
        return {**_regen(), "measured": measured}

    def refresh(self, path: Path, preload=None):
        if self._kind(path) == "assembly":
            return self._refresh_assembly(path.resolve(), {item.resolve() for item in preload or ()})
        if self._kind(path) != "drawing":
            raise CadError(CAPABILITY_UNSUPPORTED, "CATIA refresh supports native products and review drawings")
        path = path.resolve()
        expected = {item.resolve() for item in preload or ()}
        try:
            with self._copy_for_update(path) as staged, self._operation(f"refresh {path}"):
                loaded = self._loaded_paths()
                with self._cold_document(path, "drawing") as working:
                    before = self._drawing_report(path, working, loaded, check_values=False)
                package = {Path(file) for file in before["model_package_files"]}
                if not expected <= package:
                    raise CadError(NATIVE_ERROR, "CATIA drawing did not resolve its updated working models")
                digests = {file: _digest(file) for file in package}
                pairs = {file: staged.parent / file.relative_to(path.parent) for file in package}
                for file, copy in pairs.items():
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    copyfile(file, copy)
                    if _digest(copy) != digests[file]:
                        raise CadError(NATIVE_ERROR, "CATIA drawing model package changed while staging")
                with self._cold_document(staged, "drawing") as doc:
                    copied = self._drawing_report(staged, doc, loaded, check_values=False)
                    verify_refresh(relocate_drawing(before, path.parent, staged.parent), copied,
                                   same_bounds=True, allow_dangling=True)
                    doc.Sheets.Item(1).ForceUpdate()
                    updated = self._drawing_report(staged, doc, loaded, reanchor_balloons=True)
                    verify_refresh(copied, updated, same_bounds=False)
                    if not updated["review_only"]:
                        sheet = doc.Sheets.Item(1)
                        background = next(view for view in _items(sheet.Views) if int(view.ViewType) == BACKGROUND)
                        mark_review(doc, background, updated["size_mm"])
                        draft = self._drawing_report(staged, doc, loaded)
                        verify_revision_preserved(updated, draft)
                        updated = draft
                    doc.Save()
                with self._cold_document(staged, "drawing") as doc:
                    saved = self._drawing_report(staged, doc, loaded)
                    verify_refresh(updated, saved, same_bounds=True)
                if any(_digest(file) != digest or _digest(pairs[file]) != digest for file, digest in digests.items()):
                    raise CadError(NATIVE_ERROR, "CATIA drawing model package changed during regeneration")
                report = relocate_drawing(saved, staged.parent, path.parent)
            return {**_regen(), "native_file": str(path), "dangling": 0, "measured": report}
        except (CadError, OSError) as exc:
            return _regen(exc.message if isinstance(exc, CadError) else str(exc))

    def _refresh_assembly(self, path, expected):
        try:
            with self._copy_for_update(path) as staged, self._operation(f"refresh {path}"):
                loaded = self._loaded_paths()
                with self._cold_document(staged, "assembly") as doc:
                    before = self._assembly_report(path, doc, loaded)
                    package = {Path(file) for file in before["package_files"]}
                    if not expected <= package:
                        raise CadError(NATIVE_ERROR, "CATIA refreshed assembly does not contain the changed components")
                    digests = {file: _digest(file) for file in package}
                    doc.Product.Update()
                    doc.Save()
                with self._cold_document(staged, "assembly") as doc:
                    saved = self._assembly_report(path, doc, loaded)
                    if not same_product(before, saved, path.parent, path.parent):
                        raise CadError(NATIVE_ERROR, "CATIA assembly regeneration changed its references or fixed placements")
                if any(_digest(file) != digest for file, digest in digests.items()):
                    raise CadError(NATIVE_ERROR, "CATIA component source changed during assembly regeneration")
            saved["reference_graph"][str(path)] = saved["reference_graph"].pop(str(staged.resolve()))
            return {**_regen(), "native_file": str(path), "measured": saved}
        except (CadError, OSError) as exc:
            return _regen(exc.message if isinstance(exc, CadError) else str(exc))

    def export(self, path: Path, fmt: str, out: Path):
        return self._export(path, fmt, out)

    def _export(self, path, fmt, out, *, expected=None):
        kind = self._kind(path)
        if (kind, fmt) not in {("part", "step"), ("assembly", "step"), ("drawing", "pdf")}:
            raise CadError(CAPABILITY_UNSUPPORTED, f"CATIA V5 export format is unavailable for {kind}: {fmt}")
        if out.resolve() == path.resolve():
            raise CadError(SPEC_INVALID, "CATIA export destination must differ from its native source")
        with self._operation(f"export {fmt.upper()} from {path}"):
            loaded = self._loaded_paths()
            out.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="catia-export-", dir=out.parent) as tmp:
                stage = Path(tmp)
                with self._cold_document(path, kind) as doc:
                    report = self._document_report(path, kind, doc, loaded)
                    if expected is not None:
                        if kind == "drawing" and report["review_only"]:
                            raise CadError(NATIVE_ERROR, "CATIA archived drawing has no native release revision")
                        actual = report["reference_graph"] if kind == "assembly" else {str(path.resolve()): report["references"]}
                        graph = {Path(owner): {Path(link) for link in links} for owner, links in actual.items()}
                        if graph != expected:
                            raise CadError(NATIVE_ERROR, "CATIA native links differ from the release manifest")
                    doc.ExportData(str((stage / "exchange").resolve()), "stp" if fmt == "step" else "pdf")
                suffixes = {".stp", ".step"} if fmt == "step" else {".pdf"}
                candidates = [f for f in stage.iterdir() if f.is_file() and f.suffix.casefold() in suffixes]
                if len(candidates) != 1:
                    raise CadError(NATIVE_ERROR, f"CATIA did not create a unique {fmt.upper()} export")
                data = candidates[0].read_bytes().strip()
                if fmt == "step" and (not data.startswith(b"ISO-10303-21;") or not data.endswith(b"END-ISO-10303-21;")
                                      or not STEP_SOLID.search(data)):
                    raise CadError(NATIVE_ERROR, "CATIA STEP export lacks a complete solid exchange record")
                if fmt == "pdf" and (not data.startswith(b"%PDF-") or not data.endswith(b"%%EOF")):
                    raise CadError(NATIVE_ERROR, "CATIA PDF export lacks a complete PDF record")
                candidates[0].replace(out)
        return out

    def export_published(self, path, fmt, out, release, references):
        if self._kind(path) in {"assembly", "drawing"}:
            if path not in references:
                raise CadError(NATIVE_ERROR, "CATIA release has no verified native reference manifest")
            require_cold_export(self._loaded_paths(), published_export_files(path, release, references))
            return self._export(path, fmt, out, expected=references)
        return self.export(path, fmt, out)
