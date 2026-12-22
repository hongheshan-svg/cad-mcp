"""Run Inventor's desktop API on a Windows worker. Inventor database lengths are centimetres."""
from __future__ import annotations

import math
import re
import sys
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
from shutil import copyfile, rmtree
from tempfile import NamedTemporaryFile, TemporaryDirectory

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, SPEC_INVALID, TARGET_UNAVAILABLE, CadError
from ..base import BuildResult, CAPABILITIES, CadAdapter, ReboundFile, published_export_files, require_cold_export

MM = 0.1
DESIGN_TRACKING = "{32853F0F-3444-11D1-9E93-0060B03C1CA6}"
TRANSLATORS = {"pdf": "{0AC6FD96-2F4D-42CE-8BE0-8AEA580399E4}",
               "step": "{90AF7F40-0C01-11D5-8E83-0010B541CD80}"}
NUMERIC_EXPRESSION = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?\s*[A-Za-z]*", re.I)
USER_PARAMETER_UNITS = {"mm": (10., "mm"), "cm": (10., "mm"), "m": (10., "mm"), "in": (10., "mm"),
                        "ft": (10., "mm"), "rad": (180 / math.pi, "deg"), "deg": (180 / math.pi, "deg"),
                        "ul": (1., "unitless")}


def _items(collection):
    return (collection.Item(i) for i in range(1, collection.Count + 1))


def _regen(errors=()):
    return {"status": "errors" if errors else "ok", "errors": list(errors), "warnings": []}


def _length_name(feature: str) -> str:
    return "CADMCP_Dia_" + (re.sub(r"[^a-zA-Z0-9_]+", "_", feature).strip("_") or "Hole")


def _destination(directory, name, extension):
    if not name or name.endswith((".", " ")) or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        raise CadError(SPEC_INVALID, f"Invalid Inventor document name: {name!r}")
    return directory / f"{name}{extension}"


def _sha(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


class InventorAdapter(CadAdapter):
    supports_release_revision = True
    cad = "inventor"
    ext = {"part": ".ipt", "assembly": ".iam", "drawing": ".idw"}
    supports_broken_view = False

    def __init__(self, version: str, *, visible: bool = True, templates: dict[str, str] | None = None):
        if sys.platform != "win32":
            raise CadError(TARGET_UNAVAILABLE, "Inventor COM requires a Windows worker")
        try:
            from win32com.client import DispatchEx, constants, gencache

            self.app = gencache.EnsureDispatch(DispatchEx("Inventor.Application"))
            self.c = constants
            actual = self._release(self.app.SoftwareVersion)
            if actual != version:
                raise ValueError(f"configured {version}, found {actual}")
            self.app.Visible = visible
            self.app.SilentOperation = True
        except Exception as exc:
            raise CadError(TARGET_UNAVAILABLE, f"Cannot initialize Inventor {version}: {exc}") from exc
        self.version, self.templates = version, templates or {}

    @staticmethod
    def _release(software) -> str:
        version = str(software.DisplayVersion)
        match = re.match(r"(20\d{2})\b", version)
        if not match:
            raise ValueError(f"Unknown Inventor release {version!r}")
        return match[1]

    def info(self):
        return {"cad": self.cad, "version": self.version, "adapter": "com"}

    def capabilities(self):
        supported = ("build_part.extrude", "build_part.shaft", "build_assembly", "build_drawing", "open_existing", "set_parameters_existing",
                     "revise_plate_holes", "interference.exact", "native_readback", "export.step", "export.pdf")
        if int(self.version) >= 2025:
            supported += ("build_part.sheet_metal", "export.dxf")
        return {**dict.fromkeys(CAPABILITIES, "none"), **dict.fromkeys(supported, "partial")}

    def file_version(self, path: Path):
        if path.suffix.lower() not in self.ext.values() or not path.is_file():
            return None
        try:
            return self.cad, self._release(self.app.FileManager.SoftwareVersionSaved(str(path.resolve())))
        except Exception:
            return None

    def _kind(self, path):
        return next((kind for kind, ext in self.ext.items() if path.suffix.lower() == ext), None)

    def _loaded(self):
        return {Path(doc.FullFileName).resolve(): doc for doc in _items(self.app.Documents) if doc.FullFileName}

    @contextmanager
    def _document(self, path: Path, *, visible=False, write=False):
        path = path.resolve()
        before = self._loaded()
        if path in before and write:
            raise CadError(NATIVE_ERROR, f"Close {path} in Inventor before editing its on-disk copy")
        try:
            opened = self.app.Documents.Open(str(path), visible)
            if Path(opened.FullFileName).resolve() != path:
                raise CadError(NATIVE_ERROR, f"Inventor opened {opened.FullFileName!r} instead of {path}")
            if write and not opened.IsModifiable:
                raise CadError(NATIVE_ERROR, f"Inventor cannot modify {path}")
            yield opened
        finally:
            introduced = {p: doc for p, doc in self._loaded().items() if p not in before}
            if owner := introduced.pop(path, None):
                owner.Close(True)
            if introduced:
                self.unload_generated(list(introduced))

    def unload_generated(self, paths):
        docs = self._loaded()
        order = {"drawing": 0, "assembly": 1, "part": 2}
        for path in sorted((p.resolve() for p in paths), key=lambda p: order.get(self._kind(p), 3)):
            if doc := docs.get(path):
                if path in self._loaded():
                    doc.Close(True)

    def _new_document(self, kind):
        document_kind = "part" if kind == "sheet_metal" else kind
        name = {"part": "kPartDocumentObject", "assembly": "kAssemblyDocumentObject", "drawing": "kDrawingDocumentObject"}[document_kind]
        doc_type = getattr(self.c, name)
        template = self.templates.get(kind)
        if not template:
            if kind == "sheet_metal":
                from .sheet_metal import SUBTYPE

                params = (self.c.kDefault_DraftingStandard, SUBTYPE)
            else:
                params = (self.c.kISO_DraftingStandard,) if kind == "drawing" else ()
            template = self.app.FileManager.GetTemplateFile(doc_type, self.c.kMetricSystemOfMeasure, *params)
        if Path(template).suffix.lower() != self.ext[document_kind]:
            raise CadError(CAPABILITY_UNSUPPORTED, f"Inventor {kind} template must be {self.ext[document_kind]}: {template}")
        return self.app.Documents.Add(doc_type, template, False)

    def _set_identity(self, doc, part_no, title):
        props = doc.PropertySets.Item(DESIGN_TRACKING)
        props.ItemByPropId(self.c.kPartNumberDesignTrackingProperties).Value = part_no
        props.ItemByPropId(self.c.kDescriptionDesignTrackingProperties).Value = title

    @staticmethod
    def _update(doc):
        if not doc.Update2(False) or doc.RequiresUpdate:
            raise CadError(NATIVE_ERROR, "Inventor did not complete the native regeneration")

    @staticmethod
    def _solid(doc, *, part=False, bounds=None):
        component = doc.ComponentDefinition
        if bounds is None:
            bounds = component.RangeBox
        low, high = bounds.MinPoint, bounds.MaxPoint
        size = [(getattr(high, axis) - getattr(low, axis)) / MM for axis in "XYZ"]
        volume = float(component.MassProperties.Volume) / MM ** 3
        if not all(math.isfinite(v) and v >= 0 for v in size) or not math.isfinite(volume) or volume <= 0:
            raise CadError(NATIVE_ERROR, f"Inventor did not return finite solid dimensions and volume")
        report = {"bbox_mm": size, "volume_mm3": volume,
                  "bbox_bounds_mm": [getattr(point, axis) / MM for axis in "XYZ" for point in (low, high)]}
        if part:
            report["feature_names"] = [f.Name for f in _items(component.Features) if not f.Suppressed]
            report["holes"] = [{"name": h.Name, "count": h.HoleCenterPoints.Count, "diameter_mm": h.HoleDiameter.Value / MM}
                               for h in _items(component.Features.HoleFeatures) if not h.Suppressed and h.HoleDiameter is not None]
        return report

    def _read_solid(self, doc, *, part):
        if part:
            from .plate import read_positioned_plate
            from .shaft import read_shaft
            from .sheet_metal import read_sheet_metal

            if (shaft := read_shaft(self, doc)) is not None:
                return shaft
            if (sheet := read_sheet_metal(self, doc)) is not None:
                return sheet
            if (plate := read_positioned_plate(self, doc)) is not None:
                return plate
        return self._solid(doc, part=part)

    @staticmethod
    def _save_as(doc, path: Path):
        doc.SaveAs(str(path.resolve()), False)
        if not path.is_file() or not path.stat().st_size:
            raise CadError(NATIVE_ERROR, f"Inventor did not save {path}")

    def build_part(self, spec, resolved, out_dir):
        from .assembly import add_part_coordinate_systems
        from .plate import record_positioned_holes

        p = resolved
        if p.base_type == "shaft":
            from .shaft import build_shaft

            return build_shaft(self, spec, p, out_dir)
        if p.base_type == "sheet_metal":
            if p.tray is not None:
                raise CadError(CAPABILITY_UNSUPPORTED, "Inventor does not support the open_tray flange and finishing workflow")
            from .sheet_metal import build_sheet_metal

            return build_sheet_metal(self, spec, p, out_dir)
        if (p.base_type != "extrude" or not p.profile or p.profile.shape != "rect" or p.profile.data.get("corner_radius")
                or p.gear or p.pockets or p.bosses or p.finishes or p.casting
                or any(not h.plain_through_hole or h.face not in {"top", "bottom"} or h.at is not None for h in p.holes)):
            raise CadError(CAPABILITY_UNSUPPORTED, "Inventor supports rectangular extrusions with plain top/bottom through holes")
        path = _destination(out_dir, spec.name, self.ext["part"])
        doc = self._new_document("part")
        try:
            self._set_identity(doc, p.part_no, p.title)
            cd, tg, c = doc.ComponentDefinition, self.app.TransientGeometry, self.c
            user = cd.Parameters.UserParameters
            user.AddByValue("CADMCP_Thickness", p.thickness * MM, "mm")
            xy = cd.WorkPlanes.Item(3)  # Autodesk's default orthogonal work planes: YZ, XZ, XY.
            sketch = cd.Sketches.Add(xy)
            sketch.Name = "CADMCP_BaseProfile"
            b = p.bbox
            sketch.SketchLines.AddAsTwoPointRectangle(tg.CreatePoint2d(b.xmin * MM, b.ymin * MM),
                                                      tg.CreatePoint2d(b.xmax * MM, b.ymax * MM))
            extrudes = cd.Features.ExtrudeFeatures
            definition = extrudes.CreateExtrudeDefinition(sketch.Profiles.AddForSolid(), c.kJoinOperation)
            definition.SetDistanceExtent("CADMCP_Thickness", c.kPositiveExtentDirection)
            base = extrudes.Add(definition)
            base.Name = "Base"
            if base.Definition.Extent.Distance.Expression.strip().casefold() != "cadmcp_thickness":
                raise CadError(NATIVE_ERROR, "Inventor did not link the plate to CADMCP_Thickness")
            self._add_plain_holes(cd, xy, p.holes, plate_box=b)
            if p.holes:
                record_positioned_holes(doc, c, p.holes)
            add_part_coordinate_systems(self, cd, p.references)
            self._update(doc)
            measured = self._read_solid(doc, part=True)
            if not math.isclose(measured["volume_mm3"], p.volume_mm3, rel_tol=1e-6, abs_tol=0.01) or not all(
                math.isclose(a, value, rel_tol=1e-7, abs_tol=1e-4)
                for a, value in zip(measured["bbox_bounds_mm"], (b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax))
            ):
                raise CadError(NATIVE_ERROR, f"Inventor solid differs from the design: {measured}")
            self._save_as(doc, path)
            return BuildResult(path, _regen(), {"source": "cad", **measured})
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Inventor part build failed for {path.name}: {exc}") from exc
        finally:
            doc.Close(True)

    def _add_plain_holes(self, component, plane, holes, *, plate_box=None):
        from .plate import add_positioned_centers

        parameters = [_length_name(hole.name) for hole in holes]
        if len({name.casefold() for name in parameters}) != len(parameters):
            raise CadError(SPEC_INVALID, f"Inventor hole groups would produce duplicate parameter names: {parameters}")
        tg, c = self.app.TransientGeometry, self.c
        for hole, parameter in zip(holes, parameters):
            component.Parameters.UserParameters.AddByValue(parameter, hole.drill * MM, "mm")
            centers = component.Sketches.Add(plane)
            centers.Name = f"SK_{hole.name}"
            points = self.app.TransientObjects.CreateObjectCollection()
            if plate_box is not None:
                add_positioned_centers(self, centers, component.Parameters.UserParameters, hole, plate_box, points)
            else:
                for point in hole.instances:
                    x, y, _ = point.xyz
                    native = centers.SketchPoints.Add(tg.CreatePoint2d(x * MM, y * MM), True)
                    centers.GeometricConstraints.AddGround(native)
                    points.Add(native)
            feature = component.Features.HoleFeatures.AddDrilledByThroughAllExtent(points, parameter, c.kPositiveExtentDirection)
            feature.Name = hole.name
            if feature.HoleDiameter.Expression.strip().casefold() != parameter.casefold():
                raise CadError(NATIVE_ERROR, f"Inventor did not link {hole.name} to {parameter}")
            actual_xy = sorted((point.Geometry3d.X / MM, point.Geometry3d.Y / MM) for point in _items(feature.HoleCenterPoints))
            expected_xy = sorted(point.xyz[:2] for point in hole.instances)
            if len(actual_xy) != len(expected_xy) or any(math.dist(a, b) > 1e-4 for a, b in zip(actual_xy, expected_xy)):
                raise CadError(NATIVE_ERROR, f"Inventor changed the hole locations for {hole.name}: {actual_xy}")

    def build_assembly(self, spec, resolved, out_dir, component_files):
        from .assembly import build_assembly

        return build_assembly(self, spec, resolved, out_dir, component_files)

    def measure_interference(self, path):
        from .assembly import measure_interference

        if self._kind(path) != "assembly":
            return None
        with self._document(path) as doc:
            files, unresolved = self._native_references(doc)
            if unresolved or not files:
                raise CadError(NATIVE_ERROR, f"Inventor assembly references could not be resolved: {unresolved}")
            return {"interferences": measure_interference(self, doc)}

    def build_drawing(self, plan, model_file, out_dir, model):
        from .drawing import build_drawing

        return build_drawing(self, plan, model_file, out_dir, model)

    def plate_drawing_views(self, drawing):
        from .plate_drawing import plate_drawing_views

        with self._document(drawing) as doc:
            return plate_drawing_views(doc)

    def revise_plate_drawing(self, drawing, plan, model_file, out_dir, model):
        from .plate_drawing import plate_drawing_content, revise_ordinates, verify_plate_revision

        path, source = drawing.resolve(), model_file.resolve()
        if path != _destination(out_dir.resolve(), plan.name, self.ext["drawing"]) or source.parent != path.parent:
            raise CadError(SPEC_INVALID, "Inventor plate revision requires the drawing and its master in the same package")
        if path in self._loaded():
            raise CadError(NATIVE_ERROR, f"Close {path} in Inventor before revising its drawing file")
        original, model_digest = _sha(path), _sha(source)

        def check_master(doc):
            resolved, unresolved = self._native_references(doc)
            if resolved != [source] or unresolved:
                raise CadError(NATIVE_ERROR, "Inventor plate revision resolved a different drawing master")

        with NamedTemporaryFile(prefix="cadmcp-inventor-", suffix=path.suffix, dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
        try:
            copyfile(path, staged)
            if _sha(staged) != original:
                raise CadError(NATIVE_ERROR, "Inventor drawing changed while staging its revision")
            with self._document(source) as part, self._document(staged, write=True) as doc:
                check_master(doc)
                before = plate_drawing_content(doc)
                revise_ordinates(self, doc, plan, model, part)
                verify_plate_revision(self, doc, plan)
                doc.Save2(False)
            with self._document(staged) as doc:
                check_master(doc)
                report = verify_plate_revision(self, doc, plan)
                if plate_drawing_content(doc) != before:
                    raise CadError(NATIVE_ERROR, "Inventor plate revision changed original views, notes or tables")
            if _sha(path) != original or _sha(source) != model_digest:
                raise CadError(NATIVE_ERROR, "Inventor drawing or model changed during plate revision")
            staged.replace(path)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Inventor could not revise plate drawing {path.name}: {exc}") from exc
        finally:
            staged.unlink(missing_ok=True)
            for backup in (staged.parent / "OldVersions").glob(f"{staged.stem}.*{staged.suffix}"):
                backup.unlink()
        rendered = {"dim_refs": [row["name"] for row in report["dimensions"]], "revision_rows": report["revision_rows"]}
        return BuildResult(path, _regen(), extra={"rendered": rendered})

    @staticmethod
    def _native_references(doc):
        files, unresolved = [], []
        for ref in _items(doc.File.ReferencedFileDescriptors):
            filename = str(ref.FullFileName or "")
            if not filename or ref.ReferenceMissing or ref.ReferenceDisabled or ref.ReferenceInternalNameDifferent:
                unresolved.append(filename or "unnamed reference")
            else:
                path = Path(filename)
                if path.is_absolute() and path.is_file():
                    files.append(path.resolve())
                else:
                    unresolved.append(filename)
        return sorted(set(files)), unresolved

    def references(self, path):
        if self._kind(path) not in {"assembly", "drawing"}:
            return None
        with self._document(path) as doc:
            return [str(item.FullFileName) for item in _items(doc.File.ReferencedFileDescriptors) if item.FullFileName]

    def retarget(self, path, by_name, *, by_path=None):
        if self._kind(path) not in {"assembly", "drawing"}:
            return 0
        exact = {old.resolve(): new.resolve() for old, new in (by_path or {}).items()}
        expected, replacements = set(), 0
        with self._document(path, write=True) as doc:
            for item in _items(doc.File.ReferencedFileDescriptors):
                if not item.FullFileName:
                    raise CadError(NATIVE_ERROR, f"Unnamed Inventor reference in {path}")
                old = Path(item.FullFileName).resolve()
                new = exact.get(old) if by_path is not None else by_name.get(old.name.casefold())
                new = new.resolve() if new is not None else old
                if new != old:
                    item.ReplaceReference(str(new))  # Inventor checks internal file ancestry.
                    replacements += 1
                expected.add(new)
            if replacements:
                self._update(doc)
                doc.Save2(False)
        if replacements:
            with self._document(path) as doc:
                actual, unresolved = self._native_references(doc)
                if unresolved or set(actual) != expected:
                    raise CadError(NATIVE_ERROR, f"Inventor could not save all reference changes for {path}: {actual}, {unresolved}")
        return replacements

    def bind_source_copies(self, copies):
        result = {}
        by_path = {original: copy for copy, original in copies.items()}
        for copy in copies:
            if self._kind(copy) in {"assembly", "drawing"}:
                before = _sha(copy)
                if count := self.retarget(copy, {}, by_path=by_path):
                    result[copy] = ReboundFile(count, before, _sha(copy))
        return result

    def read_native(self, path):
        from .assembly import assembly_components
        from .drawing import read_drawing

        with self._document(path) as doc:
            kind = self._kind(path)
            files, unresolved = self._native_references(doc)
            result = {"source": "cad", "kind": kind, "name": path.stem, "file": str(path.resolve()),
                      "references": list(map(str, files)), "unresolved_references": unresolved}
            if kind == "assembly":
                result["components"] = assembly_components(doc)
            return {**result, **(read_drawing(doc, self.c, adapter=self) if kind == "drawing"
                                 else self._read_solid(doc, part=kind == "part"))}

    def _inspect(self, doc, kind):
        result = {"name": doc.DisplayName, "kind": kind, "features": [], "dimensions": [], "variables": [],
                  "equations": [], "properties": [], "references": []}
        if kind not in {"part", "assembly"}:
            return result
        component = doc.ComponentDefinition
        if kind == "part":
            from .plate import signed_hole_controls

            signed = {name.casefold() for name in signed_hole_controls(doc)}
            result["features"] = [{"name": f.Name, "type": str(f.Type), "suppressed": bool(f.Suppressed), "parents": []}
                                  for f in _items(component.Features)]
        else:
            from .assembly import assembly_components, signed_placement_controls

            signed = signed_placement_controls(component)
            result["components"] = assembly_components(doc)
        for collection, field in ((component.Parameters.ModelParameters, "dimensions"),
                                  (component.Parameters.UserParameters, "variables")):
            for p in _items(collection):
                if p.Units not in USER_PARAMETER_UNITS:
                    continue
                factor, unit = USER_PARAMETER_UNITS[p.Units]
                expr = str(p.Expression).strip()
                driven = not bool(NUMERIC_EXPRESSION.fullmatch(expr))
                entry = {"name": p.Name, "value": float(p.Value) * factor, "unit": unit, "driven": driven}
                if field == "variables" and unit == "mm" and p.Name.casefold() in signed:
                    entry["kind"] = "signed"
                result[field].append(entry)
                if driven:
                    result["equations"].append({"lhs": p.Name, "rhs": expr})
        return result

    def inspect(self, path):
        with self._document(path) as doc:
            return self._inspect(doc, self._kind(path))

    def open(self, path, readonly):
        return self.inspect(path)

    def apply_edits(self, path, edits):
        kind = self._kind(path)
        if kind not in {"part", "assembly"} or any(e.op not in {"set_variable", "set_dimension"} for e in edits):
            raise CadError(CAPABILITY_UNSUPPORTED, "Inventor edits support numeric model and user parameters")
        try:
            with self._document(path, write=True) as doc:
                component = doc.ComponentDefinition
                for edit in edits:
                    dims = component.Parameters
                    collection = dims.UserParameters if edit.op == "set_variable" else dims.ModelParameters
                    param = collection.Item(edit.name)
                    if param.Units not in USER_PARAMETER_UNITS or not NUMERIC_EXPRESSION.fullmatch(str(param.Expression).strip()):
                        raise CadError(SPEC_INVALID, f"Inventor parameter {edit.name} is not a free numeric parameter")
                    param.Value = edit.value / USER_PARAMETER_UNITS[param.Units][0]
                self._update(doc)
                self._read_solid(doc, part=kind == "part")
                after = self._inspect(doc, kind)
                doc.Save2(False)
            return {"regen": _regen(), "after": after, "native_file": str(path.resolve())}
        except Exception as exc:
            return {"regen": _regen([str(exc)]), "after": None}

    def regenerate(self, path):
        try:
            with self._document(path) as doc:
                self._update(doc)
        except Exception as exc:
            return _regen([str(exc)])
        return _regen()

    def refresh(self, path, preload=None):
        from .drawing import read_drawing

        try:
            with self._document(path, write=True) as doc:
                files, unresolved = self._native_references(doc)
                names = {f.name.casefold() for f in files}
                if (unresolved or (preload and not files) or any(
                    p.resolve() not in files for p in (preload or []) if p.name.casefold() in names
                )):
                    raise CadError(NATIVE_ERROR, f"Inventor resolved the wrong model for {path}: {files}, {unresolved}")
                self._update(doc)
                dangling = 0
                if self._kind(path) == "drawing":
                    drawing = read_drawing(doc, self.c, adapter=self, refresh_shaft=True)
                    if "centerlines" in drawing:
                        self._update(doc)
                        drawing = read_drawing(doc, self.c, adapter=self)
                    dangling = drawing["dangling"]
                if dangling:
                    raise CadError(NATIVE_ERROR, f"Inventor drawing has {dangling} detached annotations")
                doc.Save2(False)
            return {"status": "ok", "dangling": 0, "exports": [], "native_file": str(path.resolve())}
        except Exception as exc:
            return {"status": "errors", "errors": [str(exc)], "dangling": 0, "exports": []}

    def _translate(self, doc, fmt, out):
        if fmt not in TRANSLATORS or (fmt == "pdf") != (doc.DocumentType == self.c.kDrawingDocumentObject):
            raise CadError(CAPABILITY_UNSUPPORTED, f"Inventor cannot export this document to {fmt}")
        translator = self.app.ApplicationAddIns.ItemById(TRANSLATORS[fmt])
        if not translator.Activated:
            translator.Activate()
        doc.Activate()
        native = self.app.TransientObjects
        context, options, data = native.CreateTranslationContext(), native.CreateNameValueMap(), native.CreateDataMedium()
        context.Type = self.c.kFileBrowseIOMechanism
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".cadmcp-inventor-", dir=out.parent) as folder:
            temp = Path(folder) / out.name
            data.FileName = str(temp.resolve())
            translator.SaveCopyAs(doc, context, options, data)
            if not temp.is_file() or not temp.stat().st_size:
                raise CadError(NATIVE_ERROR, f"Inventor did not export {out}")
            temp.replace(out)
        return out

    def export(self, path, fmt, out):
        with self._document(path, visible=True) as doc:
            _, unresolved = self._native_references(doc)
            if unresolved:
                raise CadError(NATIVE_ERROR, f"Inventor cannot export unresolved references: {unresolved}")
            if fmt == "dxf" and self._kind(path) == "part":
                from .sheet_metal import export_flat_dxf

                return export_flat_dxf(self, doc, out)
            if self._kind(path) == "drawing":
                self._check_delivery_drawing(doc)
            return self._translate(doc, fmt, out)

    def _check_delivery_drawing(self, doc):
        from .shaft_drawing import read as read_shaft_drawing
        from .drawing import read_drawing
        from .plate_drawing import MARKER as PLATE_DRAWING

        attrs = getattr(doc, "AttributeSets", None)
        if attrs is not None and attrs.NameIsUsed("CADMCP_SheetDrawing"):
            if read_drawing(doc, self.c, adapter=self)["dangling"]:
                raise CadError(NATIVE_ERROR, "Inventor sheet drawing lost its flat view or native bend annotations")
        elif attrs is not None and attrs.NameIsUsed(PLATE_DRAWING):
            if read_drawing(doc, self.c, adapter=self)["dangling"]:
                raise CadError(NATIVE_ERROR, "Inventor plate drawing lost native annotations")
        else:
            read_shaft_drawing(self, doc)

    def native_documents(self, root, kinds):
        return [path for path in super().native_documents(root, kinds)
                if "oldversions" not in {parent.casefold() for parent in path.relative_to(root).parts[:-1]}]

    def prepare_release(self, staged, work, destination, source_paths):
        for folder in sorted(staged.rglob("*"), reverse=True):
            if folder.is_dir() and not folder.is_symlink() and folder.name.casefold() == "oldversions":
                rmtree(folder)
        result = {}
        for path in self.native_documents(staged, ("drawing", "assembly")):
            rel = path.relative_to(staged)
            with self._document(work / rel) as original:
                refs, unresolved = self._native_references(original)
            if unresolved:
                raise CadError(NATIVE_ERROR, f"Inventor working references for {rel} are unresolved: {unresolved}")
            internal = {ref.relative_to(work.resolve()) for ref in refs if ref.is_relative_to(work.resolve())}
            external = {ref for ref in refs if not ref.is_relative_to(work.resolve())}
            with self._document(path) as copy:
                actual, unresolved = self._native_references(copy)
                expected = {(staged / item).resolve() for item in internal} | external
                if unresolved or set(actual) != expected:
                    raise CadError(NATIVE_ERROR, f"Inventor release references do not match {rel}: {actual}, {unresolved}")
                if self._kind(path) == "drawing":
                    self._check_delivery_drawing(copy)
            result[rel.as_posix()] = {"rewritten": 0, "internal": sorted(item.as_posix() for item in internal),
                                     "external": sorted(map(str, external))}
        return result

    def stamp_release_drawing(self, path, plan, references):
        from .drawing import stamp_revision, verify_revision

        def check_references(doc):
            actual, unresolved = self._native_references(doc)
            if unresolved or set(actual) != references:
                raise CadError(NATIVE_ERROR, f"Inventor release drawing references changed: {path}: {actual}, {unresolved}")

        try:
            with self._document(path, write=True) as doc:
                check_references(doc)
                self._update(doc)
                stamp_revision(self, doc, plan)
                check_references(doc)
                doc.Save2(False)
            with self._document(path) as doc:
                check_references(doc)
                verify_revision(doc, plan)
                self._check_delivery_drawing(doc)
            backup = path.parent / "OldVersions"
            if backup.is_dir():
                rmtree(backup)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Inventor could not stamp release metadata on {path}: {exc}") from exc

    def export_published(self, path, fmt, out, release, references):
        require_cold_export(set(self._loaded()), published_export_files(path, release, references))
        for owner, expected in references.items():
            with self._document(owner) as doc:
                actual, unresolved = self._native_references(doc)
                if unresolved or set(actual) != expected:
                    raise CadError(NATIVE_ERROR, f"Inventor archive references do not match {owner}: {actual}, {unresolved}")
        return self.export(path, fmt, out)
