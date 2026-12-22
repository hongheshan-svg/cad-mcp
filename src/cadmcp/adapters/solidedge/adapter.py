"""Translate ordered part features to Solid Edge. COM geometry uses metres."""
from __future__ import annotations

import math
import re
import shutil
import sys
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, SPEC_INVALID, TARGET_UNAVAILABLE, CadError
from ...rules import rectangular_through_hole_conflict
from ..base import BuildResult, CAPABILITIES, CadAdapter, published_export_files, require_cold_export

MM = 0.001
GEOMETRY_TOLERANCE = 0.002
# Solid Edge Part and Geometry type library constants.
ORDERED = 2
SIDE_LEFT, SIDE_RIGHT = 1, 2
PROFILE_CLOSED = 1
FULL_EXTENT, NO_EXTENT = 99, 44  # FeaturePropertyConstants.igFull, igNone
REGULAR_HOLE = 33
FEATURE_OK = 1216476310
QUERY_CYLINDER = 10
BASE_NAME = "Base"
RECTANGLE_MARKER = "rectangle-v1"
THICKNESS = "CADMCP_Thickness"
HOLE_NAME = "CADMCP_Dia_"
HOLE_POSITION_PREFIXES = ("CADMCP_HoleX_", "CADMCP_HoleY_")
REFERENCE_OBJECT = -768828720  # SolidEdgeConstants.ObjectType.igReference
OCCURRENCE_OBJECT = 1610764741  # SolidEdgeConstants.ObjectType.igOccurrence


def _items(collection):
    return (collection.Item(index) for index in range(1, collection.Count + 1))


def _series(version):
    match = re.fullmatch(r"(\d+)(?:\.\d+)*", str(version).strip())
    if not match:
        raise ValueError(f"Unknown Solid Edge build number: {version!r}")
    return str(int(match[1]))


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _same(actual, expected):
    return len(actual) == len(expected) and all(math.isclose(a, b, rel_tol=0, abs_tol=GEOMETRY_TOLERANCE)
                                                for a, b in zip(actual, expected))


def _regen(*errors):
    return {"status": "errors" if errors else "ok", "errors": list(errors), "warnings": []}


class _Com:
    """Invoke the Siemens automation methods with explicit typed output parameters."""

    def __init__(self):
        import pythoncom
        from win32com.client import Dispatch, DispatchEx, VARIANT, dynamic

        self.app = DispatchEx("SolidEdge.Application")
        self.wrap = Dispatch
        self.variant = VARIANT
        self.dynamic = dynamic.DumbDispatch
        self.byref = pythoncom.VT_BYREF
        self.array = pythoncom.VT_ARRAY
        self.dispatch = pythoncom.VT_DISPATCH
        self.double = pythoncom.VT_R8
        self.long = pythoncom.VT_I4
        self.byte = pythoncom.VT_UI1
        self.boolean = pythoncom.VT_BOOL
        self.variant_type = pythoncom.VT_VARIANT
        self.missing = pythoncom.Missing

    def _invoke(self, obj, method, *args):
        proxy = self.dynamic(obj._oleobj_)
        proxy._FlagAsMethod(method)
        return getattr(proxy, method)(*args)

    def values(self, obj, method, *args, sizes):
        outputs = [self.variant(self.byref | self.double | (self.array if size else 0), (0.0,) * size if size else 0.0)
                   for size in sizes]
        self._invoke(obj, method, *args, *outputs)
        return tuple(out.value for out in outputs)

    def extrude(self, models, profile, direction, thickness):
        profiles = self.variant(self.byref | self.array | self.dispatch, [profile])
        return self._invoke(models, "AddFiniteExtrudedProtrusion", 1, profiles, direction, thickness)

    def revolve(self, models, profile, axis):
        profiles = self.variant(self.byref | self.array | self.dispatch, [profile])
        first = self.variant(self.byref | self.long, 0)
        second = self.variant(self.byref | self.long, 0)
        no_face = self.variant(self.dispatch, None)
        return self._invoke(models, "AddRevolvedProtrusion", 1, profiles, axis, SIDE_LEFT,
                            FULL_EXTENT, SIDE_RIGHT, math.tau, no_face, first,
                            NO_EXTENT, SIDE_RIGHT, 0.0, no_face, second)

    def related_count(self, dimension):
        count = self.variant(self.byref | self.long, 0)
        self._invoke(dimension, "GetRelatedCount", count)
        return count.value

    def reference_key(self, obj, method):
        key = self.variant(self.byref | self.array | self.byte, b"")
        self._invoke(obj, method, key)
        return bytes(key.value or b"")

    def balloon_terminator(self, balloon):
        reference = self.variant(self.byref | self.dispatch, None)
        xyz = [self.variant(self.byref | self.double, 0.0) for _ in range(3)]
        keypoint = self.variant(self.byref | self.boolean, False)
        self._invoke(balloon, "GetTerminator", reference, *xyz, keypoint)
        target = self.wrap(reference.value) if reference.value is not None else None
        if target is not None and target.Type == REFERENCE_OBJECT:
            target = target.Object
        return target, tuple(coord.value for coord in xyz)

    def balloon_item(self, balloon):
        item = self.variant(self.byref | self.long, 0)
        self._invoke(balloon, "GetItemNumber", item)
        return item.value

    def check_interference(self, doc, occurrences):
        search = self.variant(self.byref | self.array | self.dispatch, occurrences)
        status = self.variant(self.byref | self.long, 0)
        count, left, right, flags = [self.variant(self.byref | self.variant_type, value) for value in (0, None, None, None)]
        # The default comparison is set 1 against itself when set 2 is omitted.
        self._invoke(doc, "CheckInterference", len(occurrences), search, status,
                     self.missing, self.missing, self.missing, False, self.missing, self.missing,
                     count, left, right, flags, self.missing, False)
        return status.value, count.value, left.value or (), right.value or (), flags.value or ()

    def interference_path(self, result):
        occurrence = self.wrap(result) if result is not None else None
        if occurrence is not None and occurrence.Type == OCCURRENCE_OBJECT:
            return (str(occurrence.Name),)
        if occurrence is None or occurrence.Type != REFERENCE_OBJECT:
            raise CadError(NATIVE_ERROR, "Solid Edge interference result has an invalid occurrence reference")
        top = self.variant(self.byref | self.dispatch, None)
        total = self.variant(self.byref | self.long, 0)
        bound = self.variant(self.byref | self.long, 0)
        nested = self.variant(self.byref | self.array | self.dispatch, [])
        self._invoke(occurrence, "GetOccurrencesInPath", top, total, bound, nested)
        chain = nested.value or ()
        if top.value is None or not (total.value == bound.value == len(chain)) or any(node is None for node in chain):
            raise CadError(NATIVE_ERROR, "Solid Edge could not resolve the nested interference occurrence")
        return tuple(str(self.wrap(node).Name) for node in (top.value, *chain))

    def add_occurrence(self, occurrences, source, matrix):
        coordinates = self.variant(self.byref | self.array | self.double, matrix)
        proxy = self.dynamic(occurrences._oleobj_)
        proxy._FlagAsMethod("AddWithMatrix")
        return proxy.AddWithMatrix(source, coordinates)


class SolidEdgeAdapter(CadAdapter):
    cad = "solidedge"
    ext = {"part": ".par", "assembly": ".asm", "drawing": ".dft"}
    supports_broken_view = False
    supports_release_revision = True

    def __init__(self, version: str, *, visible: bool = True, part_template: str = "", draft_template: str = "",
                 assembly_template: str = ""):
        if sys.platform != "win32":
            raise CadError(TARGET_UNAVAILABLE, "Solid Edge COM requires a Windows worker")
        try:
            self.com = _Com()
            self.app = self.com.app
            self.revision = str(self.app.Version)
            self.version = _series(self.revision)
            if self.version != _series(version):
                raise ValueError(f"configured build series {version}, found {self.revision}")
            self.app.Visible = visible
        except Exception as exc:
            raise CadError(TARGET_UNAVAILABLE, f"Cannot initialize Solid Edge {version}: {exc}") from exc
        self.part_template = self._template(part_template, self.ext["part"])
        self.draft_template = self._template(draft_template, self.ext["drawing"])
        self.assembly_template = self._template(assembly_template, self.ext["assembly"])

    @staticmethod
    def _template(raw, suffix):
        path = Path(raw).expanduser().resolve() if raw else None
        if path and (path.suffix.casefold() != suffix or not path.is_file()):
            raise CadError(TARGET_UNAVAILABLE, f"Solid Edge template is not a {suffix} file: {path}")
        return path

    def info(self):
        return {"cad": self.cad, "version": self.version, "revision": self.revision, "adapter": "com"}

    def has_library_item(self, code):
        return False

    def capabilities(self):
        available = ("build_part.extrude", "build_part.shaft", "build_assembly", "build_drawing", "open_existing", "native_readback", "set_parameters_existing",
                     "revise_plate_holes", "interference.exact",
                     "export.step", "export.pdf")
        return {**dict.fromkeys(CAPABILITIES, "none"), **dict.fromkeys(available, "partial")}

    def _loaded(self):
        return {Path(doc.FullName).resolve(): doc for doc in _items(self.app.Documents) if doc.FullName}

    def _close_introduced(self, before):
        order = {self.ext[kind]: index for index, kind in enumerate(("drawing", "assembly", "part"))}
        introduced = [path for path in self._loaded() if path not in before]
        for path in sorted(introduced, key=lambda p: order.get(p.suffix.casefold(), 3)):
            doc = self._loaded().get(path)
            if doc is not None:
                doc.Close(False)

    @contextmanager
    def _quiet(self):
        alerts = self.app.DisplayAlerts
        self.app.DisplayAlerts = False
        try:
            yield
        finally:
            self.app.DisplayAlerts = alerts

    @contextmanager
    def _document(self, path):
        path = path.resolve()
        if path.suffix.casefold() not in self.ext.values() or not path.is_file():
            raise CadError(CAPABILITY_UNSUPPORTED, f"Solid Edge requires a saved .par, .asm or .dft document: {path}")
        before = self._loaded()
        if path in before:
            raise CadError(NATIVE_ERROR, f"Close {path} in Solid Edge before a disk operation")
        with self._quiet():
            opened = None
            try:
                doc = self.app.Documents.Open(str(path))
                opened = Path(doc.FullName).resolve()
                if opened != path:
                    raise CadError(NATIVE_ERROR, f"Solid Edge loaded {opened} instead of {path}")
                yield doc
            finally:
                try:
                    if opened is not None and opened not in before:
                        doc.Close(False)
                finally:
                    self._close_introduced(before)

    def file_version(self, path):
        if path.suffix.casefold() not in self.ext.values() or not path.is_file():
            return None
        try:
            existing = self._loaded().get(path.resolve())
            if existing is not None:
                return self.cad, _series(existing.LastSavedVersion)
            with self._document(path) as doc:
                return self.cad, _series(doc.LastSavedVersion)
        except Exception:
            return None

    def _origin_plane(self, doc, normal_axis):
        for plane in _items(doc.RefPlanes):
            normal, = self.com.values(plane, "GetNormal", sizes=(3,))
            origin, = self.com.values(plane, "GetRootPoint", sizes=(3,))
            if (math.isclose(origin[normal_axis], 0, abs_tol=1e-8)
                    and math.isclose(abs(normal[normal_axis]), 1, abs_tol=1e-8)):
                return plane, SIDE_RIGHT if normal[normal_axis] > 0 else SIDE_LEFT
        raise CadError(NATIVE_ERROR, f"Solid Edge template has no {('YZ', 'XZ', 'XY')[normal_axis]} origin plane")

    def _xy(self, profile, x, y):
        return self.com.values(profile, "Convert3DCoordinate", x * MM, y * MM, 0.0, sizes=(0, 0))

    def _bounds(self, geometry):
        low, high = self.com.values(geometry, "GetRange", sizes=(3, 3))
        if len(low) != 3 or len(high) != 3 or any(not math.isfinite(a) for a in (*low, *high)):
            raise CadError(NATIVE_ERROR, "Solid Edge returned invalid range coordinates")
        return [v / MM for pair in zip(low, high) for v in pair]

    @staticmethod
    def _model(doc):
        if doc.Models.Count != 1:
            raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge supports one solid part model")
        return doc.Models.Item(1)

    def _geometry(self, model):
        body = model.Body
        if not body.IsSolid or not body.Valid:
            raise CadError(NATIVE_ERROR, "Solid Edge model is not a valid closed solid")
        bounds = self._bounds(body)
        size = [hi - lo for lo, hi in zip(bounds[::2], bounds[1::2])]
        volume = float(body.Volume) / MM**3
        if any(n <= 0 for n in size) or not math.isfinite(volume) or volume <= 0:
            raise CadError(NATIVE_ERROR, "Solid Edge did not return positive solid dimensions and volume")
        return {"source": "cad", "kind": "part", "bbox_bounds_mm": bounds, "bbox_mm": size, "volume_mm3": volume}

    def _holes(self, model):
        rows = []
        for feature in _items(model.Holes):
            if not feature.Name.startswith(HOLE_NAME):
                raise CadError(NATIVE_ERROR, f"Unexpected Solid Edge plate hole {feature.Name!r}")
            if feature.Status != FEATURE_OK or feature.HoleData.HoleType != REGULAR_HOLE:
                raise CadError(NATIVE_ERROR, f"Solid Edge hole feature is invalid: {feature.Name}")
            faces = feature.Faces(QUERY_CYLINDER)
            if not faces.Count:
                raise CadError(NATIVE_ERROR, f"Solid Edge did not retain a cylindrical face for {feature.Name}")
            for face in _items(faces):
                cylinder = face.Geometry
                axis, = self.com.values(cylinder, "GetAxisVector", sizes=(3,))
                center, = self.com.values(cylinder, "GetBasePoint", sizes=(3,))
                diameter = 2 * float(cylinder.Radius) / MM
                depth = self._bounds(face)[-2:]
                if not _same((abs(axis[0]), abs(axis[1]), abs(axis[2])), (0, 0, 1)) or not all(
                        math.isfinite(value) for value in (*center, diameter)) or diameter <= 0:
                    raise CadError(NATIVE_ERROR, f"Solid Edge hole left the Z axis or has an invalid diameter: {feature.Name}")
                rows.append({"name": feature.Name.removeprefix(HOLE_NAME), "center_mm": [n / MM for n in center[:2]],
                             "diameter_mm": diameter, "depth_bounds_mm": depth})
        return sorted(rows, key=lambda row: (row["name"], row["center_mm"]))

    def _plate(self, model):
        if model.ExtrudedProtrusions.Count != 1:
            raise CadError(NATIVE_ERROR, "Solid Edge plate must retain one ordered base protrusion")
        base = model.ExtrudedProtrusions.Item(1)
        if base.Name != BASE_NAME or base.Status != FEATURE_OK:
            raise CadError(NATIVE_ERROR, "Solid Edge base extrusion is missing or failed")
        geometry = self._geometry(model)
        holes = self._holes(model)
        names = [BASE_NAME, *(feature.Name for feature in _items(model.Holes))]
        return {**geometry, "base_type": "extrude", "holes": holes, "feature_names": names}

    def _hole_points(self, feature):
        profile = feature.Profile
        group = feature.Name.removeprefix(HOLE_NAME)
        for index, point in enumerate(_items(profile.Holes2d), 1):
            local = self.com.values(point, "GetCenterPoint", sizes=(0, 0))
            x, y, z = (v / MM for v in self.com.values(profile, "Convert2DCoordinate", *local, sizes=(0, 0, 0)))
            if not all(math.isfinite(v) for v in (x, y, z)) or abs(z) > GEOMETRY_TOLERANCE:
                raise CadError(NATIVE_ERROR, f"Solid Edge hole {group} does not have finite XY profile geometry")
            names = tuple(f"{prefix}{group}_{index}" for prefix in HOLE_POSITION_PREFIXES)
            yield point, names, (x, y)

    @staticmethod
    def _verify_plate(report, bounds, expected):
        if conflict := rectangular_through_hole_conflict(bounds, expected):
            raise CadError(NATIVE_ERROR, f"Solid Edge {conflict}")
        if not _same(report["bbox_bounds_mm"], bounds):
            raise CadError(NATIVE_ERROR, "Solid Edge plate did not retain its planned model-space bounds")
        x0, x1, y0, y1, z0, z1 = bounds
        volume = ((x1 - x0) * (y1 - y0) - sum(math.pi * (diameter / 2)**2 for _, _, diameter in expected)) * (z1 - z0)
        if not math.isclose(report["volume_mm3"], volume, rel_tol=1e-6, abs_tol=0.03):
            raise CadError(NATIVE_ERROR, "Solid Edge plate volume differs from its solid and through holes")
        remaining = report["holes"].copy()
        matching = []
        for name, center, diameter in expected:
            found = [row for row in remaining if row["name"] == name and _same(row["center_mm"], center)
                     and _same((*row["depth_bounds_mm"], row["diameter_mm"]), (z0, z1, diameter))]
            if len(found) != 1:
                raise CadError(NATIVE_ERROR, f"Solid Edge did not form the full-depth {name} hole at {center}")
            remaining.remove(found[0])
            matching.append(found[0])
        if remaining:
            raise CadError(NATIVE_ERROR, f"Solid Edge returned unexpected hole walls: {remaining}")
        return matching

    def _expected(self, model, report, updates=None):
        edits = updates or {}
        bounds = report["bbox_bounds_mm"].copy()
        bounds[-1] = bounds[-2] + edits.get(THICKNESS, float(model.ExtrudedProtrusions.Item(1).Depth) / MM)
        holes = []
        for feature in _items(model.Holes):
            diameter = edits.get(feature.Name, float(feature.HoleData.HoleDiameter) / MM)
            for _, names, center in self._hole_points(feature):
                target = tuple(edits.get(name, value) for name, value in zip(names, center))
                holes.append((feature.Name.removeprefix(HOLE_NAME), target, diameter))
        return bounds, holes

    def build_part(self, spec, resolved, out_dir):
        from . import shaft

        p = resolved
        is_shaft = p.base_type == "shaft"
        if not is_shaft and (p.base_type != "extrude" or not p.profile or p.profile.shape != "rect" or p.profile.data.get("corner_radius")
                or p.gear or p.pockets or p.bosses or p.finishes or p.casting
                or any(not hole.plain_through_hole or hole.face not in {"top", "bottom"} or hole.at is not None for hole in p.holes)):
            raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge supports straight shafts and rectangular plates with plain round through holes")
        if (not spec.name or spec.name.endswith((".", " ")) or re.search(r'[<>:"/\\|?*\x00-\x1f]', spec.name)
                or len({h.name.casefold() for h in p.holes}) != len(p.holes)):
            raise CadError(SPEC_INVALID, "Solid Edge requires a valid filename and unique hole group names")
        path = out_dir.resolve() / (spec.name + self.ext["part"])
        if is_shaft:
            expected = shaft.spec_shape(p)
            marker, verify = shaft.SHAFT_MARKER, shaft.verify_shape
        else:
            b = p.bbox
            bounds = [b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax]
            holes = [(hole.name, inst.xyz[:2], hole.drill) for hole in p.holes for inst in hole.instances]
            expected = bounds, holes
            marker, verify = RECTANGLE_MARKER, self._verify_plate
        try:
            if path in self._loaded():
                raise CadError(NATIVE_ERROR, f"Close {path} in Solid Edge before replacing its disk copy")
            with TemporaryDirectory(prefix=".cadmcp-se-build-", dir=out_dir) as directory, self._quiet():
                staged = Path(directory) / path.name
                args = (str(self.part_template),) if self.part_template else ()
                doc = self.app.Documents.Add("SolidEdge.PartDocument", *args)
                try:
                    doc.ModelingMode = ORDERED
                    if doc.Models.Count:
                        raise CadError(SPEC_INVALID, "Solid Edge part template must contain no model")
                    if is_shaft:
                        shaft.make_shaft(self, doc, *expected)
                    else:
                        self._build_plate(doc, p)
                    self._set_properties(doc, p, marker)
                    model = self._model(doc)
                    verify(shaft.read_shaft(self, model) if is_shaft else self._plate(model), *expected)
                    doc.SaveAs(str(staged))
                finally:
                    doc.Close(False)
                if not staged.is_file() or staged.stat().st_size == 0:
                    raise CadError(NATIVE_ERROR, "Solid Edge did not save the staged part")
                with self._document(staged) as saved:
                    report = self._read(saved)
                    verify(report, *expected)
                staged.replace(path)
                report["file"] = str(path)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not build {spec.name}: {exc}") from exc
        return BuildResult(path, _regen(), report)

    def _build_plate(self, doc, part):
        plane, direction = self._origin_plane(doc, 2)
        b = part.bbox
        rectangle = ((b.xmin, b.ymin), (b.xmax, b.ymin), (b.xmax, b.ymax), (b.xmin, b.ymax))
        sketch = doc.ProfileSets.Add().Profiles.Add(plane)
        vertices = [self._xy(sketch, x, y) for x, y in rectangle]
        for start, finish in zip(vertices, vertices[1:] + vertices[:1]):
            sketch.Lines2d.AddBy2Points(*start, *finish)
        self._close_profile(sketch)
        model = self.com.extrude(doc.Models, sketch, direction, (b.zmax - b.zmin) * MM)
        model.ExtrudedProtrusions.Item(1).Name = BASE_NAME
        sketch.Visible = False
        for hole in part.holes:
            sketch = doc.ProfileSets.Add().Profiles.Add(plane)
            for instance in hole.instances:
                sketch.Holes2d.Add(*self._xy(sketch, *instance.xyz[:2]))
            self._close_profile(sketch)
            data = doc.HoleDataCollection.Add(REGULAR_HOLE, hole.drill * MM)
            native = model.Holes.AddThroughAll(sketch, direction, data)
            native.Name = HOLE_NAME + hole.name
            sketch.Visible = False
        model.Recompute()

    @staticmethod
    def _close_profile(sketch):
        if sketch.End(PROFILE_CLOSED) != 0:
            raise CadError(NATIVE_ERROR, "Solid Edge did not validate the ordered profile")

    @staticmethod
    def _set_properties(doc, part, marker):
        props = doc.Properties.Item("Custom")
        for name, value in (("CADMCP_Model", marker), ("PartNo", part.part_no), ("Title", part.title), ("Material", part.material or "")):
            props.Add(name, value)

    def build_assembly(self, spec, resolved, out_dir, component_files):
        from .assembly import compile_placements, make_assembly, verify_placements

        if not spec.name or spec.name.endswith((".", " ")) or re.search(r'[<>:"/\\|?*\x00-\x1f]', spec.name):
            raise CadError(SPEC_INVALID, f"Invalid Solid Edge assembly filename: {spec.name!r}")
        path = out_dir.resolve() / (spec.name + self.ext["assembly"])
        placements = compile_placements(resolved, component_files, path.parent)
        try:
            with self._staged_document(path) as staged, self._quiet():
                before = self._loaded()
                args = (str(self.assembly_template),) if self.assembly_template else ()
                doc = self.app.Documents.Add("SolidEdge.AssemblyDocument", *args)
                try:
                    make_assembly(self, doc, resolved, placements)
                    doc.SaveAs(str(staged))
                finally:
                    doc.Close(False)
                    self._close_introduced(before)
                with self._document(staged) as saved:
                    report = self._read(saved)
                    verify_placements(report, placements)
                staged.replace(path)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not build assembly {spec.name}: {exc}") from exc
        report["file"] = str(path)
        return BuildResult(path, _regen(), report)

    def build_drawing(self, plan, model_file, out_dir, model):
        from .drawing import make_drawing, validate_plan

        validate_plan(plan)
        source = model_file.resolve()
        path = out_dir.resolve() / (plan.name + self.ext["drawing"])
        if source.suffix.casefold() != self.ext[plan.model_kind] or source.parent != path.parent or not source.is_file():
            raise CadError(SPEC_INVALID, "Solid Edge drafts require a matching saved model in the same package")
        try:
            with self._staged_document(path) as staged, self._quiet():
                before = self._loaded()
                args = (str(self.draft_template),) if self.draft_template else ()
                doc = self.app.Documents.Add("SolidEdge.DraftDocument", *args)
                try:
                    recipe = make_drawing(self, doc, plan, source, model)
                    doc.SaveAs(str(staged))
                finally:
                    doc.Close(False)
                    self._close_introduced(before)
                with self._document(staged) as saved:
                    readback = self._read(saved)
                    if readback["references"] != [str(source)]:
                        raise CadError(NATIVE_ERROR, f"Solid Edge drawing lost its planned master {source}")
                staged.replace(path)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not build drawing {plan.name}: {exc}") from exc
        rendered = {"dim_refs": list(recipe["dimensions"]), "revision_rows": recipe["revision_rows"]}
        if plan.bom:
            rendered["bom_rows"] = [(item, code, qty) for item, code, _, qty, _ in readback["parts_list"]]
        if plan.balloons:
            rendered["balloon_items"] = [item["item"] for item in readback["balloons"]]
        return BuildResult(path, _regen(), extra={"rendered": rendered})

    def plate_drawing_views(self, drawing):
        from .drawing import plate_drawing_views

        with self._document(drawing) as doc:
            return plate_drawing_views(doc)

    def revise_plate_drawing(self, drawing, plan, model_file, out_dir, model):
        from .drawing import model_reference, plate_drawing_content, revise_plate_ordinates

        path, source = drawing.resolve(), model_file.resolve()
        if path != out_dir.resolve() / (plan.name + self.ext["drawing"]) or source.parent != path.parent:
            raise CadError(SPEC_INVALID, "Solid Edge plate revision requires the drawing and its master in the same package")
        original, model_digest = _digest(path), _digest(source)
        try:
            with self._staged_document(path) as staged:
                shutil.copyfile(path, staged)
                if _digest(staged) != original:
                    raise CadError(NATIVE_ERROR, "Solid Edge drawing changed while staging its revision")
                with self._document(staged) as doc:
                    if model_reference(doc)[0] != source:
                        raise CadError(NATIVE_ERROR, "Solid Edge plate revision resolved a different drawing master")
                    before = plate_drawing_content(self, doc)
                    recipe = revise_plate_ordinates(self, doc, plan, model)
                    doc.Save()
                with self._document(staged) as saved:
                    report = self._read(saved)
                    if report["references"] != [str(source)] or plate_drawing_content(self, saved) != before:
                        raise CadError(NATIVE_ERROR, "Solid Edge plate revision changed existing drawing content or references")
                if _digest(path) != original or _digest(source) != model_digest:
                    raise CadError(NATIVE_ERROR, "Solid Edge drawing or model changed during plate revision")
                staged.replace(path)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not revise plate drawing {path.name}: {exc}") from exc
        rendered = {"dim_refs": list(recipe["dimensions"]), "revision_rows": report["revision_rows"]}
        return BuildResult(path, _regen(), extra={"rendered": rendered})

    def measure_interference(self, path):
        from .assembly import measure_interference, verify_package

        if path.suffix.casefold() != self.ext["assembly"]:
            raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge interference requires an assembly")
        try:
            preloaded = set(self._loaded())
            with self._document(path) as doc:
                loaded_dependencies = preloaded & verify_package(doc)
                if loaded_dependencies:
                    raise CadError(NATIVE_ERROR, "Close the assembly references in Solid Edge before measuring from disk: "
                                   + ", ".join(str(source) for source in sorted(loaded_dependencies)))
                return measure_interference(self.com, doc)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not measure interference in {path.name}: {exc}") from exc

    @contextmanager
    def _staged_document(self, path):
        # Save with the same sibling-relative links as the final file.
        if path in self._loaded():
            raise CadError(NATIVE_ERROR, f"Close {path} in Solid Edge before replacing its disk copy")
        staged = path.with_name(f".cadmcp-{uuid4().hex}{path.suffix}")
        try:
            yield staged
        finally:
            staged.unlink(missing_ok=True)

    @staticmethod
    def _model_marker(doc):
        try:
            return doc.Properties.Item("Custom").Item("CADMCP_Model").Value
        except Exception:
            return None

    def _read(self, doc):
        suffix = Path(doc.FullName).suffix.casefold()
        if suffix == self.ext["assembly"]:
            from .assembly import read_assembly

            return read_assembly(self, doc)
        if suffix == self.ext["drawing"]:
            from .drawing import read_drawing

            return read_drawing(self, doc)
        from .shaft import SHAFT_MARKER, read_shaft

        marker = self._model_marker(doc)
        model = self._model(doc)
        if marker == SHAFT_MARKER:
            report = read_shaft(self, model)
        elif marker == RECTANGLE_MARKER:
            report = self._plate(model)
            indices = {}
            for hole in self._verify_plate(report, *self._expected(model, report)):
                name = hole["name"]
                indices[name] = hole["index"] = indices.get(name, 0) + 1
                hole["position_index"] = indices[name]
                hole["coordinate_controls"] = {axis: f"{prefix}{name}_{indices[name]}"
                                               for axis, prefix in zip("xy", HOLE_POSITION_PREFIXES)}
        else:
            report = self._geometry(model)
        if marker in {RECTANGLE_MARKER, SHAFT_MARKER}:
            report.update(references=[], unresolved_references=[])
        return {**report, "file": str(Path(doc.FullName).resolve())}

    def _controls(self, model):
        values = {THICKNESS: float(model.ExtrudedProtrusions.Item(1).Depth) / MM}
        for feature in _items(model.Holes):
            values[feature.Name] = float(feature.HoleData.HoleDiameter) / MM
            for _, names, center in self._hole_points(feature):
                values.update(zip(names, center))
        return values

    def read_native(self, path):
        try:
            with self._document(path) as doc:
                return self._read(doc)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge native readback failed for {path}: {exc}") from exc

    def open(self, path, readonly):
        return {**self.read_native(path), "readonly": readonly}

    def _inspection(self, doc):
        from .shaft import controls

        result = self._read(doc)
        if result.get("base_type") == "shaft":
            variables = controls(result)
        else:
            variables = self._controls(self._model(doc)) if self._model_marker(doc) == RECTANGLE_MARKER else {}
        return {**result, "name": Path(doc.FullName).stem,
                "features": [{"name": name, "suppressed": False, "parents": [] if name == BASE_NAME else [BASE_NAME]}
                             for name in result.get("feature_names", [])],
                "variables": [{"name": key, "value": value, "unit": "mm", "driven": False,
                               **({"kind": "signed"} if key.startswith(HOLE_POSITION_PREFIXES) else {})}
                              for key, value in variables.items()],
                "dimensions": result.get("dimensions", []), "equations": [], "properties": []}

    def inspect(self, path):
        try:
            with self._document(path) as doc:
                return self._inspection(doc)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge inspection failed for {path}: {exc}") from exc

    def apply_edits(self, path, edits):
        from . import shaft

        try:
            updates = {edit.name: edit.value for edit in edits if edit.op == "set_variable"}
            if len(updates) != len(edits) or not all(math.isfinite(v) for v in updates.values()):
                raise CadError(SPEC_INVALID, "Solid Edge edits need distinct finite part controls")
            path = path.resolve()
            if path in self._loaded():
                raise CadError(NATIVE_ERROR, f"Close {path} in Solid Edge before editing its disk copy")
            original = _digest(path)
            with TemporaryDirectory(prefix=".cadmcp-se-edit-", dir=path.parent) as directory:
                staged = Path(directory) / path.name
                shutil.copyfile(path, staged)
                with self._document(staged) as doc:
                    marker = self._model_marker(doc)
                    if marker not in {RECTANGLE_MARKER, shaft.SHAFT_MARKER}:
                        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge edits require a generated plate or shaft")
                    model = self._model(doc)
                    before = self._read(doc)
                    controls = shaft.controls(before) if marker == shaft.SHAFT_MARKER else self._controls(model)
                    if not updates.keys() <= controls.keys():
                        raise CadError(SPEC_INVALID, "Solid Edge part does not have the requested controls")
                    if any(value <= 0 and not name.startswith(HOLE_POSITION_PREFIXES) for name, value in updates.items()):
                        raise CadError(SPEC_INVALID, "Solid Edge length and diameter controls must be positive")
                    if marker == shaft.SHAFT_MARKER:
                        expected = shaft.edit_shaft(self, doc, model, before, updates)
                        verify = shaft.verify_shape
                    else:
                        expected = self._expected(model, before, updates)
                        if conflict := rectangular_through_hole_conflict(*expected):
                            raise CadError(SPEC_INVALID, f"Solid Edge {conflict}")
                        self._edit_plate(model, updates)
                        verify = self._verify_plate
                    verify(self._read(doc), *expected)
                    doc.Save()
                with self._document(staged) as saved:
                    after = self._inspection(saved)
                    verify(after, *expected)
                    if marker == RECTANGLE_MARKER:
                        actual = {row["name"]: row["value"] for row in after["variables"]}
                        intended = {**controls, **updates}
                        if actual.keys() != intended.keys() or any(
                                not _same((actual[name],), (value,)) for name, value in intended.items()):
                            raise CadError(NATIVE_ERROR, "Solid Edge reopened with different original plate controls")
                if _digest(path) != original:
                    raise CadError(NATIVE_ERROR, f"Solid Edge source changed during edit: {path}")
                staged.replace(path)
                after["file"] = str(path)
            return {"regen": _regen(), "after": after, "native_file": str(path)}
        except Exception as exc:
            return {"regen": _regen(str(exc)), "after": None}

    def _edit_plate(self, model, updates):
        if THICKNESS in updates:
            model.ExtrudedProtrusions.Item(1).Depth = updates[THICKNESS] * MM
        for feature in _items(model.Holes):
            if feature.Name in updates:
                feature.HoleData.HoleDiameter = updates[feature.Name] * MM
            for point, names, center in list(self._hole_points(feature)):
                if any(name in updates for name in names):
                    x, y = (updates.get(name, value) for name, value in zip(names, center))
                    point.SetCenterPoint(*self._xy(feature.Profile, x, y))
        model.Recompute()

    def regenerate(self, path):
        from .drawing import update_drawing

        try:
            with self._document(path) as doc:
                if path.suffix.casefold() == self.ext["drawing"]:
                    update_drawing(self, doc)
                elif path.suffix.casefold() == self.ext["assembly"]:
                    doc.UpdateAll()
                else:
                    self._model(doc).Recompute()
                self._read(doc)
        except Exception as exc:
            return _regen(str(exc))
        return _regen()

    def references(self, path):
        from .drawing import model_reference

        if path.suffix.casefold() == self.ext["assembly"]:
            return self.read_native(path)["references"]
        if path.suffix.casefold() != self.ext["drawing"]:
            return None
        with self._document(path) as doc:
            source, _ = model_reference(doc)
        return [str(source)]

    def refresh(self, path, preload=None):
        from .assembly import placements_from, verify_placements
        from .drawing import model_reference, update_drawing

        try:
            suffix = path.suffix.casefold()
            if suffix not in {self.ext["drawing"], self.ext["assembly"]}:
                raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge refresh supports assemblies and drawings")
            path = path.resolve()
            original = _digest(path)
            placement = None
            with self._staged_document(path) as staged:
                shutil.copyfile(path, staged)
                with self._document(staged) as doc:
                    if suffix == self.ext["assembly"]:
                        placement = placements_from(self._read(doc))
                        actual = [source for source, _ in placement.values()]
                    else:
                        source, _ = model_reference(doc)
                        actual = [source]
                    if any(source.parent != path.parent or any(p.name.casefold() == source.name.casefold()
                                                                and p.resolve() != source for p in preload or ()) for source in actual):
                        raise CadError(NATIVE_ERROR, f"Solid Edge resolved the wrong model while refreshing {path}")
                    if placement is None:
                        update_drawing(self, doc)
                    else:
                        doc.UpdateAll()
                    doc.Save()
                with self._document(staged) as saved:
                    report = self._read(saved)
                    if placement is not None:
                        verify_placements(report, placement)
                if _digest(path) != original:
                    raise CadError(NATIVE_ERROR, f"Solid Edge document changed during refresh: {path}")
                staged.replace(path)
        except Exception as exc:
            return {**_regen(str(exc)), "dangling": 0, "exports": []}
        return {**_regen(), "dangling": 0, "exports": [], "native_file": str(path)}

    def prepare_release(self, staged, work, destination, source_paths):
        return self._prepare_release(staged, work)

    def prepare_release_with_stamps(self, staged, work, destination, source_paths, stamp):
        return self._prepare_release(staged, work, stamp)

    def _prepare_release(self, staged, work, stamp=None):
        from .assembly import occurrence_source, placements_from, verify_placements
        from .drawing import model_reference, update_drawing, verify_drawing_preserved

        records, placements = {}, {}
        owners = self.native_documents(staged, ("assembly", "drawing"))
        for owner in sorted(owners, key=lambda path: path.suffix.casefold() == self.ext["drawing"]):
            relative = owner.relative_to(staged)
            working = work / relative
            before = self.read_native(working)
            pairs = {Path(item): owner.with_name(Path(item).name).resolve() for item in before["references"]}
            if any(original.parent != working.parent.resolve() or not wrapped.is_file() for original, wrapped in pairs.items()):
                raise CadError(NATIVE_ERROR, f"Solid Edge release needs a complete package for {relative}")
            rewritten = 0
            with self._document(owner) as doc:
                if before["kind"] == "drawing":
                    original, = pairs
                    master = pairs[original]
                    source, _ = model_reference(doc)
                    if source != master:
                        link = doc.ModelLinks.Item(1)
                        link.ChangeSource(str(master))
                        rewritten = 1
                    if rewritten or master.suffix.casefold() == self.ext["assembly"]:
                        update_drawing(self, doc)
                        doc.Save()
                else:
                    expected = {name: (pairs[path], pose) for name, (path, pose) in placements_from(before).items()}
                    native = {str(o.Name): o for o in _items(doc.Occurrences)}
                    if native.keys() != expected.keys() or len(native) != doc.Occurrences.Count:
                        raise CadError(NATIVE_ERROR, f"Solid Edge release lost occurrence names in {relative}")
                    for name, (source, _) in expected.items():
                        occurrence = native[name]
                        if occurrence_source(occurrence) != source:
                            occurrence.Replace(str(source), False)
                            rewritten += 1
                    if rewritten:
                        doc.UpdateAll()
                    verify_placements(self._read(doc), expected)
                    placements[relative] = expected
                    if rewritten:
                        doc.Save()
            saved = self.read_native(owner)
            actual = set(saved["references"])
            if actual != {str(path) for path in pairs.values()}:
                raise CadError(NATIVE_ERROR, f"Solid Edge did not save package references for {relative}: {actual}")
            if before["kind"] == "drawing":
                verify_drawing_preserved(before, saved)
            record = {"rewritten": rewritten, "internal": sorted(p.relative_to(staged).as_posix() for p in pairs.values()), "external": []}
            original, packaged = _digest(working), _digest(owner)
            if original != packaged:
                record.update(work_sha256=original, sha256=packaged)
            records[relative.as_posix()] = record
        if stamp is not None:
            stamp(records)
        if records:
            self._verify_portable_package(staged, records, placements)
        return records

    def stamp_release_drawing(self, path, plan, references):
        from .drawing import stamp_revision, verify_drawing_preserved

        def verify(report):
            if {Path(ref).resolve() for ref in report["references"]} != references:
                raise CadError(NATIVE_ERROR, f"Solid Edge stamped drawing has incorrect references: {path}")
            if report["revision"] != plan.title_block["revision"] or not report["revision_table_editable"]:
                raise CadError(NATIVE_ERROR, f"Solid Edge did not retain the title revision and editable table: {path}")

        try:
            with self._document(path) as doc:
                before = self._read(doc)
                stamp_revision(self, doc, plan)
                stamped = self._read(doc)
                verify(stamped)
                verify_drawing_preserved(before, stamped, changing_revision=True)
                doc.Save()
            saved = self.read_native(path)
            verify(saved)
            verify_drawing_preserved(stamped, saved)
            if saved["revision_table"] != stamped["revision_table"]:
                raise CadError(NATIVE_ERROR, f"Solid Edge native revision table changed on reopening {path}")
            if (pdf := path.with_suffix(".pdf")).is_file():
                self.export(path, "pdf", pdf)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not stamp release metadata on {path}: {exc}") from exc

    def _verify_portable_package(self, staged, records, placements):
        from .assembly import verify_placements

        with TemporaryDirectory(prefix=".cadmcp-se-relocate-", dir=staged.parent) as folder:
            root = Path(folder)
            moved = root / "moved"
            for source in self.native_documents(staged, ("part", "assembly", "drawing")):
                target = moved / source.relative_to(staged)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            # The release's staging path disappears during publication. Test that exact condition.
            hidden = root / "staging-source"
            staged.rename(hidden)
            try:
                for owner, record in records.items():
                    readback = self.read_native(moved / owner)
                    if set(readback["references"]) != {str((moved / item).resolve()) for item in record["internal"]}:
                        raise CadError(NATIVE_ERROR, f"Solid Edge document {owner} is not portable with its components")
                    if Path(owner) in placements:
                        expected = {name: ((moved / source.relative_to(staged)).resolve(), pose)
                                    for name, (source, pose) in placements[Path(owner)].items()}
                        verify_placements(readback, expected)
            finally:
                hidden.rename(staged)

    def export_published(self, path, fmt, out, release, references):
        require_cold_export(set(self._loaded()), published_export_files(path, release, references))
        for owner, expected in references.items():
            actual = {Path(item).resolve() for item in self.references(owner) or ()}
            if actual != expected:
                raise CadError(NATIVE_ERROR, f"Solid Edge archive references do not match {owner}: {actual}")
        return self.export(path, fmt, out)

    def export(self, path, fmt, out):
        from .assembly import verify_package

        drawing = path.suffix.casefold() == self.ext["drawing"]
        part = path.suffix.casefold() == self.ext["part"]
        if (fmt, drawing) not in {("step", False), ("pdf", True)}:
            raise CadError(CAPABILITY_UNSUPPORTED, f"Solid Edge {fmt} export is unavailable")
        try:
            with TemporaryDirectory(prefix=".cadmcp-se-step-", dir=out.parent) as directory:
                work = Path(directory)
                stage = work / path.name if part else path
                target = work / ("export.pdf" if drawing else "export.stp")
                signature = b"%PDF-" if drawing else b"ISO-10303-21;"
                original = _digest(path)
                if part:
                    shutil.copyfile(path, stage)
                with self._document(stage) as doc:
                    if self._read(doc)["kind"] == "assembly":
                        verify_package(doc)
                    doc.SaveAs(str(target))
                with target.open("rb") as stream:
                    if stream.read(len(signature)) != signature:
                        raise CadError(NATIVE_ERROR, f"Solid Edge did not produce {fmt.upper()} data")
                if _digest(path) != original:
                    raise CadError(NATIVE_ERROR, "Solid Edge export source changed during translation")
                target.replace(out)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Solid Edge could not export {path} as {fmt.upper()}: {exc}") from exc
        return out
