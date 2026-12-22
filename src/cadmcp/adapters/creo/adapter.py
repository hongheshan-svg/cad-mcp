"""Creo 适配器：Creopyson → CREOSON（J-Link）。

已实现（CREOSON 原生能力）：连接与版本设定、打开、参数读写、再生、质量属性、另存、导出。
从零建模与出图细节：配置 toolkit: {host, port} 后走 cadmcp_tk（Creo TOOLKIT 异步程序，docs/CREO_TOOLKIT.md）；
未配置时 build_part 如实返回 CAPABILITY_UNSUPPORTED，出图细节退回 CREOSON 扩展 ext.cadmcp_*。
⚠ 尚未在实机验证，见 docs/WINDOWS_TEST.md。
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass
from math import dist, isclose, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ...detailing import check_through_hole_callouts
from ...changeset import _sha256
from ...annotation_refs import annotation_index, annotation_reference_report
from ...assembly_quality import AssemblyPlacementControls, NativeOccurrence, PlacementDatumUpdate
from ...errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, TARGET_UNAVAILABLE, CadError
from ...ir.resolve import ResolvedPart
from ...native_bom import BOM_PROPERTIES, DrawingBomRow, NativeBomOccurrence, check_reference, property_key
from ...pdf_delivery import drawing_sheet_sizes
from ..base import (CAPABILITIES, BuildResult, CadAdapter, PlateDependentSnapshot, PlateDrawingBaseline,
                    export_verified_pdf, published_export_files, require_cold_export, verify_published_references)
from . import bom as native_bom, revision
from . import plate_hole_table
from .compile import compile_assembly_tk, compile_part, compile_part_tk, hole_diameter_parameters
from .edit import LENGTH_TO_MM, MASS_TO_KG, CreoEditor, unit_factor
from .files import CreoSave, check_resident, document_name, document_version, open_document, resident_file
from .shaft_drawing import AXIAL_PREFIX, OVERALL, VIEW as SHAFT_VIEW, drawing_metadata, requirements_from_model, verify_shaft_drawing
from .toolkit import ToolkitError


def creo_kind(path: Path) -> str:
    """part.prt / part.prt.3（Creo 带版本号的文件名）→ part"""
    ext = Path(document_name(path.name)).suffix.lower()
    return {".prt": "part", ".asm": "assembly", ".drw": "drawing"}.get(ext, "unknown")


@dataclass(frozen=True)
class CreoPlateDrawingBaseline(PlateDrawingBaseline):
    content: tuple
    layout: dict
    bindings: dict
    pitches: dict
    hole_table: dict | None = None


class CreoAdapter(CadAdapter):
    cad = "creo"
    supports_broken_view = False  # Toolkit 没有创建断开视图的函数（只有 ProDrawingViewBrokenVisibleArea Get/Set）
    delivers_drawing_pdf = True
    tracks_external_references = True
    verifies_native_edit_interference = True
    tk: Any = None  # ToolkitClient（配置 toolkit 时）

    @property
    def supports_release_revision(self):
        return self.tk is not None

    @property
    def tracks_native_specs(self):
        return self.supports_release_revision

    def __init__(self, version: str, host: str = "localhost", port: int = 9056, start_part: str = "",
                 udf_dir: str = "", library_root: str = "", home: str | None = None,
                 templates: dict[str, str] | None = None, sheet_unit_scale: float = 1.0,
                 view_map: dict[str, str] | None = None, toolkit: dict[str, Any] | None = None):
        try:
            import creopyson  # type: ignore[import-not-found]
        except ImportError:
            raise CadError(TARGET_UNAVAILABLE, "creopyson not installed", hint="uv sync --extra windows") from None
        self.version = version
        self.ext = {"part": ".prt", "assembly": ".asm", "drawing": ".drw"}
        self.start_part, self.udf_dir, self.library_root = start_part, udf_dir, library_root
        self.templates, self.sheet_unit_scale, self.view_map = templates or {}, sheet_unit_scale, view_map or {}  # 出图用
        self.c = creopyson.Client(ip_adress=host, port=port)
        self.tk = None
        if toolkit:  # 首次使用时才连接；连不上报 TARGET_UNAVAILABLE 并给启动提示
            from .toolkit import ToolkitClient
            self.tk = ToolkitClient(**toolkit)
        self.editor = CreoEditor(self.c, self.tk)
        try:
            self.c.connect()
        except Exception as e:  # noqa: BLE001
            raise CadError(TARGET_UNAVAILABLE, f"cannot reach CREOSON at {host}:{port}: {e}",
                           hint="先运行 CreosonSetup 启动 CREOSON 服务，并启动对应版本的 Creo") from None
        major = int(version.split(".")[0])
        if major <= 7:
            self.c.creo_set_creo_version(major)  # Creo 7 需显式设置，否则部分再生操作报错
        if not self.c.is_creo_running():
            raise CadError(TARGET_UNAVAILABLE, "Creo is not running for this CREOSON session",
                           hint="启动 Creo 后重试（或用 creoson 的 creo_start）")

    def info(self) -> dict[str, Any]:
        return {"cad": "creo", "version": self.version, "adapter": "creoson+toolkit" if self.tk else "creoson"}

    def has_library_item(self, code: str) -> bool:
        """标准件库中是否有原生 Creo 模型 <library_root>/<编码>.prt；没有时平台生成包络块占位。"""
        return bool(self.library_root) and (Path(self.library_root) / f"{code}.prt").exists()

    def capabilities(self) -> dict[str, str]:
        caps = {c: "none" for c in CAPABILITIES}
        caps.update({"open_existing": "full", "set_parameters_existing": "full", "mass_properties": "full",
                     "native_readback": "partial", "export.step": "partial", "export.pdf": "partial", "build_drawing": "partial"})
        if self.tk is not None:
            caps.update({"build_part.extrude": "partial", "build_part.shaft": "partial", "build_assembly": "partial",
                         "build_assembly.offset_csys": "partial",
                         "interference.exact": "partial", "revise_plate_holes": "partial", "bom.native": "partial",
                         "drawing.native_tolerances": "partial", "drawing.native_layout": "partial"})
        elif self.start_part and self.udf_dir:
            caps.update({"build_part.extrude": "partial", "build_part.shaft": "partial"})
        return caps

    def file_version(self, path: Path) -> tuple[str, str] | None:
        """从 Creo 文件头读取版本（格式需实机核对；探针脚本会打印文件头）。"""
        try:
            with path.open("rb") as native:
                head = native.read(4096).decode("latin-1")
        except OSError:
            return None
        if not head.startswith("#UGC"):
            return None
        m = re.search(r"Creo(?: Parametric)?\s+(\d+)\.0", head)
        return ("creo", f"{m.group(1)}.0") if m else ("creo", self.version)

    def open(self, path: Path, readonly: bool) -> dict[str, Any]:
        name = open_document(self.c, path, display=True, activate=True)
        params = self.c.parameter_list(file_=name)
        return {"kind": creo_kind(path), "name": name, "parameters": params}

    def read_native(self, path: Path) -> dict[str, Any]:
        from .drawing import overall_dimension_bindings
        from .plate_drawing import PITCH_PREFIX, PREFIX as ORDINATE_PREFIX

        name = self.editor.open(path, display=False)
        kind = creo_kind(path)
        result: dict[str, Any] = {"kind": kind, "name": name, "file": str(path.resolve()), "source": "cad"}
        try:
            if kind != "drawing":
                unit = self.c.file_get_length_units(file_=name)
                factor = unit_factor(unit, LENGTH_TO_MM)
                if factor is None:
                    raise ValueError(f"unknown length unit {unit!r}")
                box = self.c.geometry_bound_box(file_=name)
                # IR (x, y, z) = Creo (x, -z, y).
                size = [(float(box[axis + "max"]) - float(box[axis + "min"])) * factor for axis in "xzy"]
                if not all(isfinite(v) and v >= 0 for v in size):
                    raise ValueError(f"invalid outline: {box}")
                result["bbox_mm"] = size
            if kind == "part":
                volume = float(self.c.file_massprops(file_=name)["volume"]) * factor ** 3
                if not isfinite(volume) or volume < 0:
                    raise ValueError(f"invalid solid volume: {volume}")
                result["volume_mm3"] = volume
                result["feature_names"] = [f["name"] for f in self.c.feature_list(file_=name) or [] if f.get("name")]
                shaft = self.editor.verify_shaft(name, volume_mm3=volume)
                if shaft is not None:
                    result["shaft"] = shaft
                plate = self.editor.verify_plate(name, box=box, volume_mm3=volume)
                if plate is not None:
                    result.update(plate)
                return result
            if kind == "drawing":
                result["view_count"] = len(self.c.drawing_list_views(drawing=name) or [])
                annotation_refs = self._annotation_references(name)
                result.update(annotation_reference_report(annotation_refs))
                if annotation_refs is not None:
                    result["tolerance_frames"] = [row for row in annotation_refs if row["kind"] == "gtol"]
                    result["datum_tags"] = [row for row in annotation_refs if row["kind"] == "datum"]
                    result["surface_finishes"] = [row for row in annotation_refs if row["kind"] == "surface_finish"]
                native = revision.parameters(self.c, name)
                if (bindings := overall_dimension_bindings(native)) is not None:
                    result["overall_dimension_bindings"] = bindings
                if bom := native_bom.managed(native, self.tk, name):
                    result["native_bom"] = bom
                if (self.tk is not None or any(key.startswith((ORDINATE_PREFIX, PITCH_PREFIX)) for key in native)
                        or drawing_metadata(self.c, name) is not None or plate_hole_table.metadata(native)):
                    annotations = self._drawing_details(name, include_dimension_targets=annotation_refs is not None)
                    for field in ("dimensions", "note_texts"):
                        if not isinstance(annotations.get(field), list):
                            raise ValueError(f"missing or invalid Toolkit drawing field {field}")
                        result[field] = annotations[field]
                    if "note_details" in annotations:
                        if not isinstance(annotations["note_details"], list):
                            raise ValueError("invalid Toolkit drawing field note_details")
                        result["note_details"] = annotations["note_details"]
                    if "shaft_drawing" in annotations:
                        result["shaft_drawing"] = annotations["shaft_drawing"]
                    if "hole_row_pitches" in annotations:
                        result["hole_row_pitches"] = annotations["hole_row_pitches"]
                    for field in ("hole_table_rows", "hole_table_bindings", "hole_table_box", "plate_drawing_views"):
                        if field in annotations:
                            result[field] = annotations[field]
                    if self.tk is not None and revision.TABLE_PARAMETER in native:
                        table = revision.owned_table(native, self.tk.call("drw.readback", drawing=name))
                        result.update(revision=native.get(revision.REVISION_PARAMETER), revision_rows=table["displayed_rows"][1:])
            files, unresolved = self.editor.resolved_references(name)
            return {**result, "references": list(map(str, files)), "unresolved_references": unresolved}
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo native readback failed for {path}: {exc}") from exc

    def read_cold_native(self, path: Path, expected_references: set[Path]) -> dict[str, Any]:
        return self._read_cold_native(path)

    def read_assembly_revision(self, path: Path, references: set[Path]) -> dict:
        return self._read_cold_native(path, include_coordinate_targets=True)

    def _read_cold_native(self, path: Path, *, include_coordinate_targets=False) -> dict[str, Any]:
        with self._loaded_document(path) as name:
            if creo_kind(path) != "drawing" and self.c.file_open_errors(file_=name):
                raise CadError(NATIVE_ERROR, f"Creo reported retrieval errors for {path}")
            report = self.read_native(path)
            if report["kind"] == "assembly":
                report["assembly_state"] = self._read_assembly_state(name, include_constraints=True,
                                                                     include_coordinate_targets=include_coordinate_targets)
            return report

    def assembly_occurrences(self, native):
        # ProMatrix uses row vectors. IR coordinates are (Creo X, -Creo Z, Creo Y).
        axes, signs = (0, 2, 1), (1, -1, 1)
        occurrences = []
        for native_id, instance, model, data in native["assembly_state"]["occurrences"]:
            if any(abs(data[i][3] - (i == 3)) > 1e-6 for i in range(4)):
                raise ValueError(f"invalid Creo affine placement for {instance}")
            transform = [[data[axes[j]][axes[i]] * signs[i] * signs[j] for j in range(3)]
                         + [data[3][axes[i]] * signs[i]] for i in range(3)]
            transform.append([0., 0., 0., 1.])
            occurrences.append(NativeOccurrence(native_id, model.casefold(), (instance, model), transform, instance))
        return occurrences

    def shaft_revision_edits(self, part, native):
        from .shaft import BORE, GEOMETRY_EPS, controlled_shaft

        if not controlled_shaft(part):
            return None
        values = {f"CADMCP_SHAFT_{kind}{i}": value for i, step in enumerate(part.shaft_steps, 1)
                  for kind, value in zip("LD", step, strict=True)}
        if part.shaft_bores:
            values[BORE] = part.shaft_bores[0]["d"]
        controls = native.get("shaft", {}).get("parameters_mm", {})
        if controls.keys() != values.keys():
            return None
        return [{"op": "set_variable", "name": name, "value": value} for name, value in values.items()
                if abs(controls[name] - value) > GEOMETRY_EPS]

    def _read_assembly_state(self, name, *, include_constraints=False, include_coordinate_targets=False):
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo assembly readback requires Toolkit")
        options = {"include_constraints": True} if include_constraints else {}
        if include_coordinate_targets:
            options["include_coordinate_targets"] = True
        state = self.tk.call("asm.occurrences", asm=Path(name).stem, **options)
        components, constraints = [], []
        for row in state["occurrences"]:
            transform = row["transform"]
            if (len(transform) != 4 or any(len(vector) != 4 for vector in transform)
                    or not all(isfinite(value) for vector in transform for value in vector)):
                raise ValueError(f"invalid Creo component placement for {row['instance']}")
            components.append((row["id"], row["instance"], row["model"],
                               tuple(tuple(round(value, 7) for value in vector) for vector in transform)))
            if include_constraints:
                if not isinstance(items := row.get("constraints"), list):
                    raise CadError(CAPABILITY_UNSUPPORTED, "Creo Toolkit did not return native placement constraints",
                                   hint="Rebuild and deploy the current Creo Toolkit plugin")
                constraints.append((row["id"], [{**item, **({"offset": round(item["offset"], 7)} if "offset" in item else {})}
                                                for item in items]))
        if not components or len({row[0] for row in components}) != len(components):
            raise ValueError("Creo did not report identifiable active occurrences")
        return {"features": state["features"], "occurrences": sorted(components), "constraints": sorted(constraints)}

    def get_parameters(self, path: Path) -> list[dict[str, Any]]:
        return self.c.parameter_list(file_=document_name(path.name))

    def measure_interference(self, path):
        if self.tk is None or creo_kind(path) != "assembly":
            return None
        with self._loaded_document(path) as name:
            return self._measure_loaded_interference(path, name)

    def read_assembly_bom(self, path, references):
        metadata = {}

        def read(row, owner, depth):
            if depth > 20:
                raise ValueError(f"assembly nested deeper than 20 at {owner}")
            name = document_name(Path(row["file"]).name)
            info = self.c.file_get_fileinfo(file_=name) if self.c.file_exists(name) else None
            file = resident_file(info, name) if info else None
            if file is None:
                raise ValueError(f"Creo BOM component {name} has no loaded saved file")
            kind = creo_kind(file)
            if kind not in {"assembly", "part"}:
                raise ValueError(f"unsupported Creo BOM component {file}")
            if owner is not None:
                check_reference(owner, file, references)
            elif file != path:
                raise ValueError(f"Creo BOM opened {file} instead of {path}")
            if file not in metadata:
                props = {key: str(param["value"]) for param in self.c.parameter_list(file_=name) or ()
                         if (key := property_key(param["name"])) in BOM_PROPERTIES and not param.get("encoded")}
                mass = self.c.file_massprops(file_=name).get("mass")
                factor = unit_factor(self.c.file_get_mass_units(file_=name), MASS_TO_KG) if mass is not None else None
                mass_kg = float(mass) * factor if factor is not None else None
                metadata[file] = (props, mass_kg if mass_kg is not None and isfinite(mass_kg) and mass_kg >= 0 else None)
            props, mass_kg = metadata[file]
            children = tuple(read(child, file, depth + 1) for child in row.get("children") or ())
            return NativeBomOccurrence(file, kind, str(row.get("seq_path") or name), None, props, mass_kg, children)

        try:
            with self._loaded_document(path) as name:
                if self.c.file_open_errors(file_=name):
                    raise ValueError(f"Creo reported retrieval errors for {path}")
                hierarchy = self.c.bom_get_paths(file_=name, paths=True, skeletons=False, top_level=False, exclude_inactive=True)
                head = hierarchy["children"]
                if not isinstance(head, dict):
                    raise ValueError("CREOSON did not return an assembly occurrence hierarchy")
                return read({"file": name, **head}, None, 0)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not read the BOM for {path.name}: {exc}") from exc

    def read_drawing_bom(self, drawing, assembly, configuration):
        try:
            with self._loaded_document(drawing) as name:
                refs, unresolved = self._load_active_references(drawing)
                if set(refs) != {assembly} or unresolved:
                    raise CadError(CHECKS_NOT_PASSED, "drawing does not reference the selected saved assembly")
                table = native_bom.managed(revision.parameters(self.c, name), self.tk, name)
                if table is None:
                    raise CadError(CAPABILITY_UNSUPPORTED, "Creo drawing requires a managed native BOM repeat region",
                                   hint="用 templates.assembly_bom_table 配置的重复区域表出图")
                if table["assembly"] != Path(document_name(assembly.name)).stem.casefold():
                    raise CadError(CHECKS_NOT_PASSED, "Creo BOM repeat region refers to another assembly")
                refs, unresolved = self._load_active_references(assembly)
                if unresolved:
                    raise CadError(CHECKS_NOT_PASSED, f"Creo could not resolve BOM components: {unresolved}")
                by_model: dict[str, set[Path]] = {}
                for path in refs:
                    by_model.setdefault(Path(document_name(path.name)).stem.casefold(), set()).add(path)
                rows = []
                for row in table["rows"]:
                    files = by_model.get(row["model"], set())
                    if len(files) != 1:
                        raise CadError(CHECKS_NOT_PASSED, f"Creo BOM item {row['item']} does not identify one loaded model")
                    (file,) = files
                    rows.append(DrawingBomRow(row["item"], row["part_no"], row["qty"], file,
                                              title=row["title"], material=row["material"]))
                return rows
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not read the BOM for {drawing.name}: {exc}") from exc

    def _measure_loaded_interference(self, path, name):
        try:
            pending, checked = [name], set()
            loaded = set()
            while pending:
                document = pending.pop()
                if document.casefold() in checked:
                    continue
                checked.add(document.casefold())
                references, unresolved = self.editor.resolved_references(document, active_only=True)
                if unresolved:
                    raise ValueError(f"could not resolve active references of {document}: {unresolved}")
                loaded.update(references)
                pending.extend(document_name(ref.name) for ref in references if creo_kind(ref) == "assembly")
            pairs = self.tk.call("asm.interference", asm=Path(name).stem)["pairs"] if loaded else []
            if not isinstance(pairs, list) or any(len(row["components"]) != 2 or any(not label or label == "?" for label in row["components"])
                                                  or not isfinite(row["volume_mm3"]) or row["volume_mm3"] < 0 for row in pairs):
                raise ValueError("invalid Creo interference results")
            result = {"interferences": pairs, "file": str(path.resolve()), "references": sorted(map(str, loaded))}
            if any("component_paths" not in row for row in pairs):
                result["partial_occurrence_paths"] = True
            return result
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not measure interference in {path.name}: {exc}") from exc

    def prepare_edit_measurement(self, paths):
        self._require_saved_measurement_documents(paths, self.editor.session_models())
        self.unload_generated(paths)

    def _require_saved_measurement_documents(self, paths, resident, *, operation="原生干涉检查"):
        for path in paths:
            if name := resident.get(document_name(path.name).casefold()):
                check_resident(self.c, path)
                if self.tk.call("model.modified", name=name).get("modified") is not False:
                    raise CadError(NATIVE_ERROR, f"Creo document has unsaved changes or could not be verified: {name}",
                                   hint=f"保存工作文件后再进行{operation}")

    def measure_edit_interference(self, path, preload):
        before = self.editor.session_models()
        self._require_saved_measurement_documents([path, *preload], before)
        previous_dir = self.c.creo_pwd()
        try:
            for document in preload:
                self.editor.open(document, display=False)
            result = self.measure_interference(path)
            self._require_saved_measurement_documents([path, *map(Path, result["references"])], before)
            return result
        finally:
            try:
                opened = self.editor.session_models()
                self._unload_release_models([opened[key] for key in opened.keys() - before.keys()])
            finally:
                self.c.creo_cd(previous_dir)

    def set_parameters(self, path: Path, updates: dict[str, Any]) -> dict[str, Any]:
        for k, v in updates.items():
            self.c.parameter_set(k, v, file_=document_name(path.name), no_create=True)
        return self.regenerate(path)

    def regenerate(self, path: Path) -> dict[str, Any]:
        try:
            self.c.file_regenerate(file_=document_name(path.name))
        except Exception as e:  # noqa: BLE001
            return {"status": "errors", "errors": [str(e)], "warnings": []}
        return {"status": "ok", "errors": [], "warnings": []}

    def mass_properties(self, path: Path) -> dict[str, Any]:
        return self.c.file_massprops(file_=document_name(path.name))

    # ---- 修改现有模型（逻辑在 edit.py）----
    def inspect(self, path: Path) -> dict[str, Any]:
        return self.editor.inspect(path)

    def _verify_coordinate_datum(self, model, name, frame, identity=None):
        try:
            readback = self.tk.call("datum.csys_readback", model=model, feature=name)
            ids = readback["id"], readback["geometry_id"]
            actual = readback["frame"]
            if (any(type(value) is not int or value < 0 for value in ids)
                    or (identity is not None and ids != identity)
                    or len(actual) != 4 or any(len(row) != 4 for row in actual)
                    or any(type(value) not in (int, float) or not isfinite(value) for row in actual for value in row)
                    or actual[3] != [0, 0, 0, 1]
                    or any(dist(a[:3], b[:3]) > 1e-5 or abs(a[3] - b[3]) > .001 for a, b in zip(actual[:3], frame[:3]))):
                raise ValueError("native coordinate system identity or frame differs from the specification")
            return ids
        except (ToolkitError, KeyError, ValueError, TypeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"could not verify Creo datum {name} in {model}", hint=str(exc)) from exc

    def check_part_datums(self, path, changes):
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo part datum edits require Toolkit")
        with self._loaded_document(path) as model:
            controls = []
            for name, (before, after) in changes.items():
                feature_id, geometry_id = self._verify_coordinate_datum(model, name, before)
                controls.append(PlacementDatumUpdate(feature_id, name, after, geometry_id=geometry_id))
        return tuple(controls)

    def verify_saved_datums(self, path, datums):
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo saved datum verification requires Toolkit")
        self.prepare_edit_save(path, [])
        with self._loaded_document(path) as model:
            for datum in datums:
                self._verify_coordinate_datum(model, datum.name, datum.frame, (datum.feature_id, datum.geometry_id))

    def apply_edits(self, path: Path, edits: list[Any], *, datum_updates=()) -> dict[str, Any]:
        if not datum_updates:
            return self.editor.apply_edits(path, edits)

        def update_datums(model):
            for datum in datum_updates:
                axes = list(zip(*datum.frame[:3]))
                reply = self.tk.call("datum.csys", model=model, feature=datum.name, id=datum.feature_id,
                                     origin=axes[3], x_dir=axes[0], y_dir=axes[1])
                if reply.get("id") != datum.feature_id:
                    raise CadError(CHECKS_NOT_PASSED, f"Creo did not retain part datum {datum.name}")

        result = self.editor.apply_edits(path, edits, before_regenerate=update_datums)
        if result["regen"]["status"] != "errors":
            written = Path(result["native_file"])
            digest = result["saved_edit_verification"]["sha256"]
            if _sha256(written) != digest:
                raise CadError(CHECKS_NOT_PASSED, f"{written.name} changed before saved datum readback")
            with self._loaded_document(written) as model:
                for datum in datum_updates:
                    self._verify_coordinate_datum(model, datum.name, datum.frame, (datum.feature_id, datum.geometry_id))
            if _sha256(written) != digest:
                raise CadError(CHECKS_NOT_PASSED, f"{written.name} changed during saved datum readback")
            result["regen"]["part_datum_sha256"] = digest
        return result

    def prepare_edit_save(self, path: Path, dependents: list[Path]) -> None:
        loaded = self.editor.session_models()
        if self.tk is None:
            resident = [p.name for p in dependents if document_name(p.name).casefold() in loaded]
            if resident:
                raise CadError(NATIVE_ERROR, f"Creo has open dependent documents: {', '.join(resident)}",
                               hint="保存并关闭列出的装配或工程图后再进行原生改版")
            return
        paths = [*dependents, path]
        self._require_saved_measurement_documents(paths, loaded, operation="原生改版")
        self.unload_generated(paths)

    def inspect_saved_controls(self, path: Path, configuration: str | None) -> dict[str, Any]:
        if self.tk is not None:
            self._require_saved_measurement_documents([path], self.editor.session_models(), operation="复核原生编辑")
        self.unload_generated([path])
        with self._loaded_document(path) as name:
            return self.editor._inspect(name)

    def references(self, path: Path) -> list[str] | None:
        return self.editor.references(path)

    def reference_paths(self, path: Path, preload=()) -> set[Path] | None:
        if creo_kind(path) not in {"assembly", "drawing"}:
            return None
        with self._loaded_document(path, preload) as name:
            paths, unresolved = self.editor.resolved_references(name, active_only=True)
            if unresolved:
                raise CadError(NATIVE_ERROR, f"unresolved Creo references for {path}", hint=str(unresolved))
            return {ref.resolve() for ref in paths}

    def require_cold_external_references(self, paths: set[Path]) -> None:
        if paths:
            self._require_cold_release_files(self.editor.session_models(), paths)

    def document_version(self, filename: str) -> tuple[str, int]:
        return document_version(filename)

    def refresh(self, path: Path, preload: list[Path] | None = None, *, defer_pdf: bool = False,
                drawing_weight: str | None = None, expected_annotations: list[dict] | None = None) -> dict[str, Any]:
        # CREOSON refresh already leaves PDF delivery to the caller.
        def check_drawing(name):
            report = annotation_reference_report(self._annotation_references(name), expected_annotations)
            if report.get("dangling"):
                return report
            self._check_drawing_callouts(name)
            if drawing_weight is not None:
                revision.set_text(self.c, name, "CADMCP_MASS", drawing_weight)
            return report

        return self.editor.refresh(path, preload, check_drawing=check_drawing)

    @staticmethod
    def _assembly_move_controls(state, moves, possible_followers, datums):
        constraints = dict(state["constraints"])
        features = {row["id"]: row["name"] for row in state["features"]}
        following, updates = {}, {}
        for native_id in moves:
            rows = constraints.get(native_id, ())
            if native_id in datums:
                name, frame = datums[native_id]
                target = rows[0].get("target_feature_id") if len(rows) == 1 else None
                if (type(target) is not int or target not in features or features[target].casefold() != name.casefold()
                        or rows[0]["type"] != 6 or rows[0].get("target_path") != [] or type(rows[0].get("target_datum")) is not int):
                    raise CadError(CAPABILITY_UNSUPPORTED, f"Creo component {native_id} is not mated to its registered datum {name}")
                for other, other_rows in constraints.items():
                    if other != native_id and any(row.get("target_path") == [] and row.get("target_feature_id") == target for row in other_rows):
                        raise CadError(CAPABILITY_UNSUPPORTED, f"Creo placement datum {name} is shared by multiple components")
                updates[native_id] = PlacementDatumUpdate(target, name, frame, geometry_id=rows[0]["target_datum"])
                continue
            if len(rows) == 1:
                constraint, = rows
                # ProAsmcompConstrType: PRO_ASM_FIX (13), PRO_ASM_CSYS (6).
                if constraint["type"] == 13:
                    continue
                target = possible_followers.get(native_id)
                if (target is not None and constraint["type"] == 6 and constraint.get("target_path") == [target]
                        and type(constraint.get("target_datum")) is int):
                    following[native_id] = target
                    continue
            raise CadError(CAPABILITY_UNSUPPORTED,
                           f"Creo component {native_id} requires a single FIX constraint or a verified coordinate mate to its target occurrence")
        return AssemblyPlacementControls(following, updates)

    def check_assembly_moves(self, path, native, moves, possible_followers, datums, parameters):
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo assembly placement edits require Toolkit")
        names = [key.upper() for key in parameters]
        if len(set(names)) != len(names) or any(not re.fullmatch(r"[A-Z][A-Z0-9_]{0,19}", name, re.ASCII) for name in names):
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo assembly controls require distinct names of up to 20 ASCII letters, digits and underscores")
        return self._assembly_move_controls(native["assembly_state"], moves, possible_followers, datums)

    def move_assembly(self, path, moves, controls, parameters, preload):
        stored_parameters = {f"CADMCP_ASM_{param.upper()}": value for param, value in parameters.items()}

        def modify(name):
            if controls.followers or controls.datums:
                state = self._read_assembly_state(name, include_constraints=True, include_coordinate_targets=True)
                datums = {native_id: (record.name, record.frame) for native_id, record in controls.datums.items()}
                if self._assembly_move_controls(state, moves, controls.followers, datums) != controls:
                    raise CadError(CHECKS_NOT_PASSED, "Creo assembly constraints changed after placement preflight")
            for datum in controls.datums.values():
                result = self.tk.call("asm.offset_csys", asm=Path(name).stem, name=datum.name, id=datum.feature_id, frame=datum.frame)
                if result.get("id") != datum.feature_id:
                    raise CadError(CHECKS_NOT_PASSED, f"Creo did not retain placement datum {datum.name}")
            for native_id, transform in moves.items():
                if native_id not in controls.followers and native_id not in controls.datums:
                    moved = self.tk.call("asm.move_fixed", asm=Path(name).stem, id=native_id, transform=transform)
                    if moved.get("id") != native_id:
                        raise CadError(CHECKS_NOT_PASSED, f"Creo did not acknowledge moving component {native_id}")
            for param, value in stored_parameters.items():
                self.tk.call("model.param_set", name=Path(name).stem, param=param, value=value, type="double")

        report = self.editor.refresh(path, preload, before_regenerate=modify)
        if report["status"] != "errors":
            written = Path(report["native_file"])
            digest = _sha256(written)
            with self._loaded_document(written, tuple(preload)) as name:
                for datum in controls.datums.values():
                    self._verify_coordinate_datum(name, datum.name, datum.frame, (datum.feature_id, datum.geometry_id))
                values = revision.parameters(self.c, name)
                for param, value in stored_parameters.items():
                    stored = values.get(param)
                    if not isinstance(stored, (float, int)) or not isclose(stored, value, rel_tol=1e-10, abs_tol=1e-10):
                        raise CadError(CHECKS_NOT_PASSED, f"saved Creo assembly parameter {param} differs from {value}")
                report["after"] = self.editor._inspect(name)
            if _sha256(written) != digest:
                raise CadError(CHECKS_NOT_PASSED, f"Creo assembly {written.name} changed during saved placement readback")
            report["placement_sha256"] = digest
        return report

    def _check_drawing_callouts(self, name: str) -> None:
        native_bom.managed(revision.parameters(self.c, name), self.tk, name)
        annotations = self._drawing_details(name, refresh=True, shaft_only=self.tk is None)
        self._verify_drawing_callout_annotations(annotations)

    def _annotation_references(self, name: str) -> list[dict] | None:
        if self.tk is None:
            return None
        try:
            result = self.tk.call("drw.annotation_references", drawing=Path(name).stem)
        except ToolkitError as exc:
            if exc.code == "UNKNOWN_CMD":
                return None
            raise
        items = result["items"]
        if not isinstance(items, list):
            raise ValueError("invalid Toolkit drawing annotation inventory")
        return items

    def _verify_native_annotation_references(self, name: str) -> None:
        report = annotation_reference_report(self._annotation_references(name))
        if report.get("dangling"):
            raise CadError(NATIVE_ERROR, f"{name} has unresolved native drawing annotation references",
                           hint=str(report["dangling_details"]))

    def _plate_tolerance_frames(self, name, baseline=None):
        annotations = self._annotation_references(name)
        frames = [row for row in annotations if row["kind"] in {"gtol", "datum", "surface_finish"}] if annotations is not None else None
        report = annotation_reference_report(frames, baseline)
        if report.get("dangling"):
            message = "changed native tolerance frames before save" if baseline is not None else "has unresolved native tolerance frames"
            raise CadError(CHECKS_NOT_PASSED, f"{name} {message}", hint=str(report["dangling_details"]))
        return frames

    @staticmethod
    def _verify_drawing_callout_annotations(annotations):
        if "note_details" not in annotations:
            return
        unit_to_mm = unit_factor(annotations.get("drawing_units"), LENGTH_TO_MM)
        errors = check_through_hole_callouts(annotations["note_details"], unit_to_mm)
        if errors:
            raise ValueError("\n".join(errors))
        from .drawing import HOLE_PARAMETER_REFERENCE, require_linked_hole_note

        for note in annotations["note_details"]:
            if HOLE_PARAMETER_REFERENCE.search(note.get("symbolic_text", "")):
                require_linked_hole_note(note)

    def _drawing_details(self, name: str, *, refresh: bool = False, shaft_only: bool = False,
                         include_dimension_targets: bool = False) -> dict[str, Any]:
        from .drawing import CREO_VIEW, view_name
        from .plate_drawing import ordinate_metadata, pitch_metadata, verify_ordinates, verify_pitches

        metadata = drawing_metadata(self.c, name)
        parameters = revision.parameters(self.c, name)
        ordinates, pitches = ordinate_metadata(parameters), pitch_metadata(parameters)
        table = plate_hole_table.metadata(parameters)
        managed = metadata is not None or bool(ordinates or pitches or table)
        if not managed and shaft_only:
            return {}
        if managed and self.tk is None:
            raise ValueError("Creo Toolkit is required to verify this managed drawing")
        args = {"drawing": Path(name).stem}
        if include_dimension_targets:
            args["include_dimension_targets"] = True
        if metadata is not None:
            args["section_view"] = SHAFT_VIEW
        try:
            annotations = self.tk.call("drw.annotations", **args)
        except ToolkitError as exc:
            if refresh and not managed and exc.code == "UNKNOWN_CMD":
                return {}  # Older Toolkit bridges predate annotation readback.
            raise
        plate = None
        if ordinates or pitches or table:
            refs, unresolved = self.editor.resolved_references(name)
            if unresolved or len(refs) != 1 or creo_kind(refs[0]) != "part":
                raise ValueError(f"Creo plate drawing must reference one loaded plate: {refs}, {unresolved}")
            plate = self.editor.verify_plate(document_name(refs[0].name))
            if ordinates:
                verify_ordinates(annotations, ordinates, plate)
        if verified := verify_pitches(annotations, pitches, plate):
            annotations["hole_row_pitches"] = verified
        if table:
            state = plate_hole_table.read(self.tk, args["drawing"], table)
            annotations.update(plate_hole_table.verify(state, table, plate))
            views = self.c.drawing_list_views(drawing=name) or ()
            aliases = {view_name(view).casefold(): view for view in CREO_VIEW}
            names = [view if isinstance(view, str) else view.get("name") or view.get("view") for view in views]
            annotations["plate_drawing_views"] = [aliases[key] for value in names
                                                  if (key := str(value).casefold()) in aliases]
            annotations["plate_hole_table_native"] = state
        if metadata is None:
            return annotations
        refs, unresolved = self.editor.resolved_references(name)
        if unresolved or len(refs) != 1 or creo_kind(refs[0]) != "part":
            raise ValueError(f"Creo shaft drawing must reference one loaded part: {refs}, {unresolved}")
        model = self.editor.verify_shaft(document_name(refs[0].name))
        if not model or not model["bore_span_mm"]:
            raise ValueError("Creo shaft drawing lost its controlled hollow shaft model")
        requirements = requirements_from_model(model, metadata)
        evidence, updates = verify_shaft_drawing(annotations, requirements, refresh=refresh)
        if updates:
            for note_id, text in updates.items():
                self.tk.call("drw.update_note", drawing=args["drawing"], id=note_id, text=text)
            self.c.drawing_regenerate(drawing=name)
            annotations = self.tk.call("drw.annotations", **args)
            evidence, _ = verify_shaft_drawing(annotations, requirements)
        for symbol, row in evidence["axial"].items():
            row["ref"] = "overall_z" if symbol == OVERALL else f"step{int(symbol.removeprefix(AXIAL_PREFIX)) - 1}_len"
        return {**annotations, "shaft_drawing": evidence}

    def retarget(self, path: Path, by_name: dict[str, Path], *, by_path: dict[Path, Path] | None = None) -> int:
        """Creo 装配/工程图按"模型名 + 搜索路径"引用，文件里不存路径，回写后无需改写引用。"""
        return 0

    def _release_work_models(self, packaged_names, work):
        session = self.editor.session_models()
        work = work.resolve()
        in_work = []
        for key in packaged_names & session.keys():
            name = session[key]
            info = self.c.file_get_fileinfo(file_=name) or {}
            if (dirname := info.get("dirname")) and Path(dirname).resolve().is_relative_to(work):
                in_work.append(name)
        return in_work

    def prepare_release(self, staged: Path, work: Path, destination: Path,
                        source_paths: dict[str, str]) -> dict[str, dict[str, Any]]:
        files = self.native_documents(staged, ("part", "assembly", "drawing"))
        if not files:
            return {}
        latest = {self.document_key(path): path.resolve() for path in files}
        packaged_names = {name for _, name in latest}
        work = work.resolve()
        previous_directory = self.c.creo_pwd()
        manifest = {}
        try:
            self._unload_release_models(self._release_work_models(packaged_names, work))
            before = set(self.editor.session_models())
            for path in files:
                rel = path.relative_to(staged).as_posix()
                try:
                    name = self.editor.open(path, display=False)
                    if creo_kind(path) != "drawing" and self.c.file_open_errors(file_=name):
                        raise CadError(NATIVE_ERROR, f"Creo reported retrieval errors for {rel}")
                    shaft = self.editor.verify_shaft(name)
                    self.editor.verify_plate(name)
                    if creo_kind(path) == "drawing":
                        self._verify_native_annotation_references(name)
                    drawing_details = self._drawing_details(name, shaft_only=True) if creo_kind(path) == "drawing" else {}
                    refs, unresolved = self.editor.resolved_references(name, active_only=True)
                    if unresolved:
                        raise CadError(NATIVE_ERROR, f"unresolved Creo release references in {rel}: {unresolved}")
                    internal, external = set(), set()
                    for ref in refs:
                        key = self.document_key(ref)
                        if ref.is_relative_to(staged):
                            current = latest.get(key)
                            if ref != current:
                                raise CadError(NATIVE_ERROR, f"Creo loaded an earlier iteration for {rel}: {ref.name}",
                                               hint=f"当前归档文件为 {current.name if current else key[1]}")
                            internal.add(ref.relative_to(staged).as_posix())
                        elif key[1] in packaged_names or ref.is_relative_to(work.parent):
                            raise CadError(NATIVE_ERROR, f"Creo loaded a reference outside the package for {rel}: {ref}",
                                           hint="核对 Creo 搜索路径，并将相互依赖的原生文件放在可共同加载的归档目录")
                        else:
                            external.add(str(ref))
                    manifest[rel] = {"internal": sorted(internal), "external": sorted(external), "rewritten": 0}
                    if shaft is not None:
                        manifest[rel]["shaft"] = shaft
                    if "shaft_drawing" in drawing_details:
                        manifest[rel]["shaft_drawing"] = drawing_details["shaft_drawing"]
                    if "hole_table_bindings" in drawing_details:
                        manifest[rel]["hole_table"] = {key: drawing_details[f"hole_table_{key}"]
                                                       for key in ("rows", "bindings", "box")}
                finally:
                    opened = self.editor.session_models()
                    self._unload_release_models([opened[key] for key in opened.keys() - before])
        except CadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo release validation failed: {exc}") from exc
        finally:
            self.c.creo_cd(previous_directory)
        return manifest

    def prepare_release_with_stamps(self, staged, work, destination, source_paths, stamp):
        package = self.native_documents(staged, ("part", "assembly", "drawing"))
        for name in self._release_work_models({self.document_key(path)[1] for path in package}, work):
            result = self.tk.call("model.modified", name=name)
            if result.get("modified") is not False:
                raise CadError(NATIVE_ERROR, f"Creo document has unsaved changes or could not be verified: {name}",
                               hint="在 Creo 中保存工作文件后重新发布")

        def model_digests():
            return {path: _sha256(path) for path in self.native_documents(staged, ("part", "assembly"))}

        originals = model_digests()
        live = self.prepare_release(staged, work, destination, source_paths)
        stamp(live)
        if model_digests() != originals:
            raise CadError(NATIVE_ERROR, "Creo saved a referenced model while stamping release drawings")
        final = self.prepare_release(staged, work, destination, source_paths)
        live_by_document = {self.document_key(staged / name): record for name, record in live.items()}
        if {self.document_key(staged / name) for name in final} != live_by_document.keys():
            raise CadError(NATIVE_ERROR, "Creo release document set changed while stamping drawings")
        for name, record in final.items():
            original = live_by_document[self.document_key(staged / name)]
            if any(record[key] != original[key] for key in ("internal", "external")):
                raise CadError(NATIVE_ERROR, f"Creo release references changed while stamping {name}")
        return final

    @contextmanager
    def _release_drawing(self, path, references):
        before = set(self.editor.session_models())
        previous = self.c.creo_pwd()
        try:
            self.c.creo_cd(str(path.parent.resolve()))
            name = self.editor.open(path, display=False)
            actual, unresolved = self.editor.resolved_references(name, active_only=True)
            if set(actual) != references or unresolved:
                raise CadError(NATIVE_ERROR, f"Creo staged drawing references differ for {path}: {actual}, {unresolved}")
            yield name
        finally:
            try:
                opened = self.editor.session_models()
                self._unload_release_models([opened[key] for key in opened.keys() - before])
            finally:
                self.c.creo_cd(previous)

    def stamp_release_drawing(self, path, plan, references):
        try:
            with self._release_drawing(path, references) as name:
                args = revision.table_args(plan, name)
                native = revision.parameters(self.c, name)
                state = self.tk.call("drw.readback", drawing=name)
                owned = revision.owned_table(native, state)
                detail = self._drawing_details(name)
                original = revision.content(state, detail, owned)
                original_annotations = self._annotation_references(name)
                original_hole_table = detail.get("plate_hole_table_native")
                original_bom = native_bom.managed(native, self.tk, name)
                revision.set_text(self.c, name, revision.REVISION_PARAMETER, plan.title_block["revision"])
                if plan.title_block.get("designer") and not native.get(revision.DESIGNER_PARAMETER):
                    revision.set_text(self.c, name, revision.DESIGNER_PARAMETER, plan.title_block["designer"])
                if owned is None or owned["rows"][1:] != args["rows"]:
                    response = self.tk.call("drw.table", **args)
                    revision.record_table(self.c, name, response, len(args["rows"]))
                    if owned is not None:
                        self.tk.call("drw.delete_table", drawing=name, id=owned["id"])
                self.c.drawing_regenerate(drawing=name)
                revision.verify(self.c, name, self.tk.call("drw.readback", drawing=name), plan)
                save = CreoSave(path)
                self.c.file_save(file_=name)
                written = save.written_file().resolve()

            with self._release_drawing(written, references) as name:
                state = self.tk.call("drw.readback", drawing=name)
                owned = revision.verify(self.c, name, state, plan)
                annotations = annotation_reference_report(self._annotation_references(name), original_annotations)
                if annotations.get("dangling"):
                    raise CadError(NATIVE_ERROR, f"Creo drawing annotations lost or changed native references while stamping {path}",
                                   hint=str(annotations["dangling_details"]))
                detail = self._drawing_details(name)
                if (revision.content(state, detail, owned) != original
                        or native_bom.managed(revision.parameters(self.c, name), self.tk, name) != original_bom):
                    raise CadError(NATIVE_ERROR, f"Creo drawing contents changed while stamping {path}")
                if original_hole_table:
                    table = detail["plate_hole_table_native"]
                    positions = {row["id"]: row["at_mm"] for row in original_hole_table["notes"]}
                    if (table["cell_ids"] != original_hole_table["cell_ids"]
                            or dist(table["box_mm"], original_hole_table["box_mm"]) > 0.01
                            or not plate_hole_table.positions_match(table, positions)):
                        raise CadError(NATIVE_ERROR, f"Creo hole table or marks moved while stamping {path}")
                self.export(written, "pdf", path.parent / f"{plan.name}.pdf")
            return written
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not stamp release metadata on {path}: {exc}") from exc

    def export_regenerated_drawing(self, path, out, references):
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo drawing regeneration verification requires Toolkit")
        with self._release_drawing(path, references[path]) as name:
            drawing = Path(name).stem
            native = revision.parameters(self.c, name)

            def content():
                state = self.tk.call("drw.readback", drawing=drawing)
                detail = self._drawing_details(name)
                return (revision.content(state, detail, revision.owned_table(native, state)),
                        native_bom.managed(native, self.tk, name))

            before = content()
            annotations = self._annotation_references(name)
            if annotations is None:
                raise CadError(CAPABILITY_UNSUPPORTED, "Creo drawing regeneration verification requires native annotation readback",
                               hint="Rebuild and deploy the current Creo Toolkit plugin")
            try:
                self.c.file_display(file_=name, activate=True)
                result = self.tk.call("drw.regenerate", drawing=drawing)
            except ToolkitError as exc:
                if exc.code != "UNKNOWN_CMD":
                    raise CadError(CHECKS_NOT_PASSED, f"Creo could not regenerate all drawing sheets in {path.name}",
                                   native_code=exc.code, hint=exc.message) from exc
                raise CadError(CAPABILITY_UNSUPPORTED, "Creo Toolkit does not support drawing sheet regeneration",
                               hint="Rebuild and deploy the current Creo Toolkit plugin") from exc
            if result.get("sheet_count") != len(self._drawing_pdf_sheets(name)):
                raise CadError(CHECKS_NOT_PASSED, f"Creo did not regenerate every sheet in {path.name}")
            after = annotation_reference_report(self._annotation_references(name), annotations)
            if after["dangling"]:
                raise CadError(CHECKS_NOT_PASSED, f"drawing annotations changed after regeneration for {path.name}",
                               hint=str(after["dangling_details"]))
            if content() != before:
                raise CadError(CHECKS_NOT_PASSED, f"saved drawing content changed after regeneration for {path.name}")
            loaded, unresolved = self._load_active_references(path)
            if set(loaded) != references[path] or unresolved:
                raise CadError(CHECKS_NOT_PASSED, f"drawing references changed after regeneration for {path.name}")
            verify_published_references(path, references, self._load_active_references)
            return self.export(path, "pdf", out)

    def _unload_release_models(self, models: list[str]) -> None:
        order = {"drawing": 0, "assembly": 1, "part": 2}
        remaining = sorted(models, key=lambda name: (order.get(creo_kind(Path(name)), 3), name.casefold()))
        while remaining:
            failed = {}
            for name in remaining:
                try:
                    if self.c.file_exists(name):
                        self._erase_generated(name)
                except CadError as exc:
                    failed[name] = exc
            if len(failed) == len(remaining):
                raise next(iter(failed.values()))
            remaining = list(failed)

    def close_all(self) -> None:
        self.c.file_erase()  # 不带 file_：清出会话中所有模型（回滚前释放）

    def unload_generated(self, paths: list[Path]) -> None:
        resident = [check_resident(self.c, path) for path in paths if self.c.file_exists(document_name(path.name))]
        for name in resident:
            self._erase_generated(name)

    def unload_for_rollback(self, paths: list[Path]) -> None:
        loaded = self.editor.session_models()
        owned = []
        for path in paths:
            if name := loaded.get(document_name(path.name).casefold()):
                info = self.c.file_get_fileinfo(file_=name) or {}
                directory = Path(info.get("dirname") or ".")
                actual_name = document_name(info.get("file") or "")
                if not directory.is_absolute() or actual_name.casefold() != name.casefold():
                    raise CadError(NATIVE_ERROR, f"Creo could not identify the loaded model for {path}")
                if directory.resolve() == path.parent.resolve():
                    owned.append(name)  # A different iteration in the working directory is still owned by this change.
        self._unload_release_models(owned)

    def _erase_generated(self, name: str) -> None:
        try:
            self.c.file_erase(file_=name, erase_children=False)
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo could not unload {name}: {exc}") from exc
        if self.c.file_exists(name):
            raise CadError(NATIVE_ERROR, f"Creo kept {name} in session", hint="关闭引用该模型的文档后重试")

    def _discard_failed_build(self, name: str, log: list[dict], create_op: str) -> str | None:
        # A successful creation call establishes ownership even before the first save.
        if any(op["op"] == create_op and op["ok"] for op in log):
            try:
                if self.c.file_exists(name):
                    self._erase_generated(name)
            except Exception as exc:  # noqa: BLE001
                return str(exc)
        return None

    def _written_file(self, saved: CreoSave, log: list[dict], create_op: str) -> Path:
        try:
            return saved.written_file()
        except CadError as exc:
            cleanup = self._discard_failed_build(saved.path.name, log, create_op)
            if cleanup:
                raise CadError(exc.code, exc.message, hint=cleanup) from exc
            raise

    def build_part(self, spec, resolved, out_dir: Path) -> BuildResult:
        if self.tk is not None:
            return self._build_part_tk(spec, resolved, out_dir)
        plan = compile_part(spec, resolved)
        raise CadError(CAPABILITY_UNSUPPORTED,
                       f"Creo 从零建模需要 UDF 库与 CREOSON 扩展（计划已编译 {len(plan)} 步）",
                       hint="首期 Creo 侧先做：打开现有模型 → 改参数 → 再生 → 出 BOM；或确认是否有 TOOLKIT 授权")

    def _build_part_tk(self, spec, resolved, out_dir: Path) -> BuildResult:
        from .toolkit import run_tk_ops
        ops = compile_part_tk(spec, resolved, self.start_part)
        saved = CreoSave(out_dir / f"{spec.name.lower()}.prt")
        self.c.creo_cd(str(out_dir.resolve()))
        res = run_tk_ops(self.tk, ops, out_dir, spec.name, creo=self.c)
        oplog = str(out_dir / f"{spec.name}.oplog.json")
        rb = res["readback"]
        regen = rb.get("regen") or {}
        if res["status"] == "errors":
            failed = [r for r in res["log"] if not r["ok"]]
            where = failed[-1]["op"] if failed else "model.regenerate"
            cleanup = self._discard_failed_build(saved.path.name, res["log"], "tk.model.new_part")
            raise CadError(NATIVE_ERROR, f"Creo TOOLKIT build {spec.name} failed at {where}",
                           hint=f"查看 {oplog}；再生失败的特征：{regen.get('failed', [])}" + (f"。{cleanup}" if cleanup else ""),
                           native_code=failed[-1]["error"] if failed else str(regen.get("failed")))
        path = self._written_file(saved, res["log"], "tk.model.new_part")
        extra = {"features": rb.get("features", [])}
        if "thickness_relation" in rb:
            extra["thickness_relation"] = rb["thickness_relation"]
        if "hole_diameter_relations" in rb:
            extra["hole_diameter_relations"] = rb["hole_diameter_relations"]
        measured = {}
        if "shaft" in rb:
            measured["shaft"] = {**rb["shaft"], "source": "cad"}
            extra["shaft_relations"] = rb["shaft_relations"]
        if "plate" in rb:
            measured.update(rb["plate"], source="cad")
        return BuildResult(path, {"status": res["status"], "errors": [], "warnings": res["warnings"], "oplog": oplog},
                           measured, extra=extra)

    def build_assembly(self, spec, resolved, out_dir, component_files) -> BuildResult:
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo 从零建装配需要 TOOLKIT 服务 cadmcp_tk",
                           hint="config.yaml 中 creo 目标加 toolkit: {host, port}（见 creo_toolkit/README.md）")
        from .toolkit import run_tk_ops
        ops = compile_assembly_tk(spec, resolved, {k: str(v) for k, v in component_files.items()}, self.library_root)
        saved = CreoSave(out_dir / f"{spec.name.lower()}.asm")
        self.c.creo_cd(str(out_dir.resolve()))
        for component in dict.fromkeys(component_files.values()):
            open_document(self.c, Path(component))
        res = run_tk_ops(self.tk, ops, out_dir, spec.name)
        oplog = str(out_dir / f"{spec.name}.oplog.json")
        rb = res["readback"]
        if res["status"] == "errors":
            failed = [r for r in res["log"] if not r["ok"]]
            where = failed[-1]["op"] if failed else "model.regenerate"
            cleanup = self._discard_failed_build(saved.path.name, res["log"], "tk.asm.new")
            raise CadError(NATIVE_ERROR, f"Creo TOOLKIT assembly {spec.name} failed at {where}",
                           hint=f"查看 {oplog}；再生失败：{(rb.get('regen') or {}).get('failed', [])}" + (f"。{cleanup}" if cleanup else ""),
                           native_code=failed[-1]["error"] if failed else "")
        path = self._written_file(saved, res["log"], "tk.asm.new")
        return BuildResult(path, {"status": res["status"], "errors": [], "warnings": res["warnings"], "oplog": oplog},
                           {"source": "cad"}, {"interferences": rb.get("interferences", [])})

    def build_drawing(self, plan, model_file, out_dir, model) -> BuildResult:
        from .drawing import CreoDrawingExecutor, compile_drawing
        from .plate import POSITION_PREFIX, plate_groups
        from .plate_drawing import plan_ordinates, plan_pitches

        hole_parameters = hole_diameter_parameters(model) if self.tk is not None and isinstance(model, ResolvedPart) else None
        ordinates, pitches = {}, {}
        table, measured_plate = None, None
        if hole_parameters and (groups := plate_groups(model, hole_parameters)):
            file = self.editor.open(Path(model_file), display=False)
            if any(key.startswith(POSITION_PREFIX) for key in revision.parameters(self.c, file)):
                ordinates = plan_ordinates(plan, groups, model.bbox)
                pitches = plan_pitches(plan, groups)
                table = plate_hole_table.planned(plan, groups, model)
                if table:
                    measured_plate = self.editor.verify_plate(file)
        ops = compile_drawing(plan, str(model_file), self.templates, self.sheet_unit_scale, self.view_map,
                              toolkit=self.tk is not None, hole_parameters=hole_parameters,
                              shaft_part=model if isinstance(model, ResolvedPart) else None, plate_ordinates=ordinates,
                              plate_pitches=pitches, plate_table=table, measured_plate=measured_plate)
        ex = CreoDrawingExecutor(self.c, self.tk)
        drawing_name = plan.name or Path(document_name(Path(model_file).name)).stem
        saved = CreoSave(out_dir / f"{drawing_name}.drw")
        self.c.creo_cd(str(out_dir.resolve()))  # 图纸保存到输出目录
        res = ex.run(ops, out_dir, plan.name)
        oplog = str(out_dir / f"{plan.name}.oplog.json")
        failed = [r for r in res["log"] if not r["ok"]]
        if res["status"] == "errors":
            cleanup = self._discard_failed_build(saved.path.name, res["log"], "creoson.drawing_create")
            raise CadError(NATIVE_ERROR, f"Creo drawing {plan.name} failed at op {failed[-1]['op']}",
                           hint=f"查看 {oplog}；模板/CREOSON 连接是否正常" + (f"。{cleanup}" if cleanup else ""),
                           native_code=failed[-1]["error"])
        regen = {"status": res["status"], "errors": [], "warnings": ex.warnings, "oplog": oplog}
        rendered = {k: ex.readback[k] for k in ("views", "revision_rows", "native_bom", "hole_table_rows")
                    if k in ex.readback}
        if plan.bom and not any(op.op == "tk.drw.native_bom_readback" for op in ops):
            # Static Creo tables have no repeat-region readback operation.
            rendered["bom_readback"] = "unsupported"
        if failures := ex.drawing_failures(ops):
            rendered["operation_failures"] = failures
        if "dims" in ex.readback:  # TOOLKIT 回读
            rendered["dim_count"] = ex.readback["dims"]
        if "shaft_drawing" in ex.readback:
            rendered["shaft_drawing"] = ex.readback["shaft_drawing"]
        path = self._written_file(saved, res["log"], "creoson.drawing_create")
        extra = {"rendered": rendered,
                 "expects_overall_dimensions": any(op.op == "record.overall_dimension_bindings" for op in ops),
                 "expects_native_bom": "native_bom" in rendered}
        if "hole_table_box" in ex.readback:
            extra["hole_table_box"] = ex.readback["hole_table_box"]
        return BuildResult(path, regen, extra=extra)

    def _plate_layout(self, name, views):
        layout = {}
        for view in views:
            location = self.c.drawing_get_view_loc(view=view, drawing=name)
            center = tuple(float(location[axis]) / self.sheet_unit_scale for axis in "xy")
            scale = float(self.c.drawing_get_view_scale(view=view, drawing=name))
            if not all(isfinite(value) for value in (*center, scale)) or scale <= 0:
                raise ValueError(f"Creo view {view} returned an invalid placement")
            layout[view] = (center, scale)
        return layout

    @staticmethod
    def _plate_reissue_ops(plan, model):
        from .drawing import tk_detail_ops
        from .plate import plate_groups
        from .plate_drawing import plan_ordinates, plan_pitches

        if plan.hole_table:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo in-place plate revision does not update native hole tables")
        parameters = hole_diameter_parameters(model)
        groups = plate_groups(model, parameters)
        ordinates = plan_ordinates(plan, groups, model.bbox) if groups else {}
        pitches = plan_pitches(plan, groups)
        detail = tk_detail_ops(plan, parameters, plate_ordinates=ordinates, plate_pitches=pitches)
        return ([op for op in detail if "expected_ordinate" in op.args], [op for op in detail if "expected_pitch" in op.args])

    def capture_plate_drawing(self, drawing, model_file, model, plan):
        from .drawing import view_name
        from .plate_drawing import ordinate_metadata, pitch_metadata

        source = model_file.resolve()
        try:
            with self._release_drawing(drawing, {source}) as name:
                frames = self._plate_tolerance_frames(name)
                if sum(row["kind"] == "gtol" for row in frames or ()) < sum(dim.kind == "gtol" for dim in plan.dims):
                    raise CadError(CHECKS_NOT_PASSED, f"Creo did not read all planned native tolerance frames for {drawing.name}",
                                   hint="Use the current Creo Toolkit and verify the original drawing's visible tolerance frames")
                parameters = revision.parameters(self.c, name)
                bindings, pitches = ordinate_metadata(parameters), pitch_metadata(parameters)
                state = self.tk.call("drw.readback", drawing=Path(name).stem)
                detail = self._drawing_details(name)
                native_views = {view.casefold() for view in state["views"]}
                views = tuple(view.type for view in plan.views if view_name(view.type).casefold() in native_views)
                layout = self._plate_layout(name, [view_name(view) for view in views])
                if table := detail.get("plate_hole_table_native"):
                    tags = {(row["group"], row["index"]): row["tag"] for row in detail["hole_table_bindings"]}
                    if bindings or pitches or plate_hole_table.metadata(parameters)[2] not in views:
                        raise ValueError("Creo drawing has incompatible managed hole annotations")
                    content = revision.content(state, detail, plate_hole_table.managed(table))
                    return CreoPlateDrawingBaseline(views, content, layout, {}, {}, table, hole_tags=tags, tolerance_frames=frames)
                expected_ordinates, expected_pitches = self._plate_reissue_ops(plan, model)
                if len(bindings) != len(expected_ordinates) or not bindings or len(pitches) != len(expected_pitches):
                    raise ValueError("original drawing lacks verified native hole coordinates")
                self._verify_drawing_ordinate_ownership(detail, bindings)
                content = revision.content(state, detail, None)
                return CreoPlateDrawingBaseline(views, content, layout, bindings, pitches, tolerance_frames=frames)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not capture the original plate drawing {drawing.name}: {exc}") from exc

    def capture_plate_dependent(self, path, *, resizing=False):
        with self._loaded_document(path):
            return self._capture_loaded_plate_dependent(path, resizing=resizing)

    def _capture_loaded_plate_dependent(self, path, *, resizing):
        from .drawing import CREO_VIEW, view_name

        name = document_name(path.name)
        try:
            report = self.read_native(path)
            if report["kind"] == "assembly":
                state = self._read_assembly_state(name)
                content = state["features"], state["occurrences"]
            else:
                views = [view if isinstance(view, str) else view.get("name") or view.get("view")
                         for view in self.c.drawing_list_views(drawing=name) or ()]
                layout = self._plate_layout(name, views)
                options = {"layout_views": views} if resizing else {}
                state = self.tk.call("drw.readback", drawing=name, **options)
                annotations = report
                if resizing:
                    if "sheet_size_mm" not in state or "view_outlines_mm" not in state:
                        raise CadError(CAPABILITY_UNSUPPORTED, "Creo Toolkit did not return native sheet and view outlines",
                                       hint="Rebuild and deploy the current Creo Toolkit plugin")
                    report["drawing_weight"] = revision.parameters(self.c, name).get("CADMCP_MASS")
                    native_names = {view.casefold(): view for view in views}
                    report["plate_layout"] = {
                        "size_mm": state["sheet_size_mm"],
                        "views": {view: {"outline_mm": state["view_outlines_mm"][view], "scale": scale}
                                  for view, (_, scale) in layout.items()},
                        "roles": {role: native_names[key] for role in CREO_VIEW
                                  if (key := view_name(role).casefold()) in native_names},
                    }
                    annotations = {**report, "dimensions": [{k: v for k, v in row.items() if k != "value_mm"}
                                                           for row in report["dimensions"]]}
                    # The top rim changes Z with stock depth, while the note and hole diameter are kept.
                    annotations["note_details"] = [
                        {**note, "circular_leaders": [{k: v for k, v in rim.items() if k != "axial_mm"}
                                                     for rim in note.get("circular_leaders", ())]}
                        for note in report["note_details"]]
                content = (revision.content(state, annotations, None), layout, report.get("native_bom"))
            return PlateDependentSnapshot(report, content)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not verify native reissue content for {path.name}: {exc}") from exc

    def revise_plate_drawing(self, drawing, plan, model_file, out_dir, model, *, baseline=None):
        from .drawing import view_name
        from .plate_drawing import (PITCH_PREFIX, PREFIX, ordinate_metadata, pitch_metadata, record_ordinate,
                                    record_pitch, reissue_ordinates)

        if not isinstance(baseline, CreoPlateDrawingBaseline):
            raise CadError(NATIVE_ERROR, "Creo plate revision requires the original native drawing")
        if baseline.hole_table:
            return self._revise_plate_hole_table(drawing, plan, model_file, baseline)
        ordinate_ops, pitch_ops = self._plate_reissue_ops(plan, model)
        source = model_file.resolve()
        planned_views = {view_name(view.type): view for view in plan.views}
        saved = CreoSave(drawing)
        before_sha = _sha256(drawing)
        try:
            with self._release_drawing(drawing, {source}) as name:
                args = {"drawing": Path(name).stem}
                params = revision.parameters(self.c, name)
                if (ordinate_metadata(params) != baseline.bindings or pitch_metadata(params) != baseline.pitches
                        or planned_views.keys() != baseline.layout.keys()):
                    raise ValueError("original plate annotations or view set changed before update")
                self.c.file_display(file_=name, activate=True)
                self.c.drawing_regenerate(drawing=name)
                annotations = self.tk.call("drw.annotations", **args)
                assignments, obsolete = reissue_ordinates(annotations, baseline.bindings, ordinate_ops)
                changed = []
                for op, native_id, base_from in assignments:
                    association = op.args["expected_ordinate"]
                    view = op.args["view"]
                    if native_id is None:
                        options = self._plate_dimension_options(op, planned_views, baseline.layout)
                        result = self.tk.call("drw.dim", **args, **options, base_from=base_from)
                        native_id = result.get("id")
                        if type(native_id) is not int or native_id < 0 or native_id in baseline.bindings:
                            raise ValueError(f"Creo did not create a distinct native hole coordinate for {op.ref}")
                    changed.append((native_id, association, view))
                if len({native_id for native_id, _, _ in changed}) != len(changed):
                    raise ValueError("Creo reused a native dimension for distinct hole coordinates")
                for native_id in sorted(obsolete):
                    self.tk.call("drw.delete_ordinate", **args, view=baseline.bindings[native_id][0][2], id=native_id)
                pitches = self._reissue_plate_pitches(args, annotations, pitch_ops, planned_views, baseline)
                for key in params:
                    if key.startswith((PREFIX, PITCH_PREFIX)):
                        self.c.parameter_delete(name=key, file_=name)
                for native_id, association, view in changed:
                    record_ordinate(self.c, name, native_id, association, view)
                for native_id, association, view in pitches:
                    record_pitch(self.c, name, native_id, association, view)
                self.c.drawing_regenerate(drawing=name)
                native = self._verify_plate_reissue(name, baseline, changed, pitches)
                if baseline.tolerance_frames is not None:
                    self._plate_tolerance_frames(name, baseline.tolerance_frames)
                self.c.file_save(file_=name)
                path = saved.written_file()
                if self.document_version(path.name)[1] <= self.document_version(drawing.name)[1] or _sha256(drawing) != before_sha:
                    raise ValueError("Creo must save a new drawing iteration and retain the original")
            with self._release_drawing(path, {source}) as name:
                if self._verify_plate_reissue(name, baseline, changed, pitches) != native:
                    raise ValueError("Creo reissued annotations differed after reopening the saved drawing")
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not update the original plate drawing {drawing.name}: {exc}") from exc
        return BuildResult(path, {"status": "ok", "errors": [], "warnings": []},
                           extra={"rendered": {"views": list(planned_views), "dim_count": native["dims"]}})

    def _revise_plate_hole_table(self, drawing, plan, model_file, baseline):
        from .drawing import view_name

        original = baseline.hole_table
        source = model_file.resolve()
        saved = CreoSave(drawing)
        digest = _sha256(drawing)

        def verify(name, registry, expected, positions):
            detail = self._drawing_details(name)
            self._verify_drawing_callout_annotations(detail)
            state = self.tk.call("drw.readback", drawing=Path(name).stem)
            table = detail["plate_hole_table_native"]
            owners = {(row["group"], row["index"]): row["tag"] for row in detail["hole_table_bindings"]}
            if (plate_hole_table.metadata(revision.parameters(self.c, name)) != registry
                    or owners != baseline.hole_tags or table["rows"] != expected
                    or table["cell_ids"] != original["cell_ids"] or dist(table["box_mm"], original["box_mm"]) > 0.01
                    or revision.content(state, detail, plate_hole_table.managed(table)) != baseline.content
                    or self._plate_layout(name, baseline.layout) != baseline.layout
                    or not plate_hole_table.positions_match(table, positions)):
                raise ValueError("Creo reissue did not retain the hole table, marks and unrelated drawing content")
            return detail, state["dims"]

        try:
            with self._release_drawing(drawing, {source}) as name:
                registry = plate_hole_table.metadata(revision.parameters(self.c, name))
                if (not registry or registry[0] != original["id"]
                        or {view_name(view.type) for view in plan.views} != baseline.layout.keys()):
                    raise ValueError("original Creo hole table or view set changed before revision")
                self.c.file_display(file_=name, activate=True)
                self.c.drawing_regenerate(drawing=name)
                stem = Path(name).stem
                regenerated = plate_hole_table.read(self.tk, stem, registry)
                scale = baseline.layout[view_name(registry[2])][1]
                cells, moves, expected, positions = plate_hole_table.update_options(plan, original, regenerated, registry, scale)
                if cells or moves:
                    plate_hole_table.read(self.tk, stem, registry, moves=moves, cells=cells)
                    self.c.drawing_regenerate(drawing=name)
                detail, dims = verify(name, registry, expected, positions)
                if baseline.tolerance_frames is not None:
                    self._plate_tolerance_frames(name, baseline.tolerance_frames)
                self.c.file_save(file_=name)
                path = saved.written_file()
                if self.document_version(path.name)[1] <= self.document_version(drawing.name)[1] or _sha256(drawing) != digest:
                    raise ValueError("Creo must save a new drawing iteration and retain the original")
            with self._release_drawing(path, {source}) as name:
                cold, cold_dims = verify(name, registry, expected, positions)
                saved_positions = {row["id"]: row["at_mm"] for row in detail["plate_hole_table_native"]["notes"]}
                if cold_dims != dims or not plate_hole_table.positions_match(cold["plate_hole_table_native"], saved_positions):
                    raise ValueError("Creo hole table differed after reopening the saved drawing")
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not revise the original hole table {drawing.name}: {exc}") from exc
        return BuildResult(path, {"status": "ok", "errors": [], "warnings": []},
                           extra={"hole_table_box": cold["hole_table_box"],
                                  "rendered": {"views": list(baseline.layout), "dim_count": cold_dims,
                                               "hole_table_rows": cold["hole_table_rows"]}})

    @staticmethod
    def _plate_dimension_options(op, planned_views, layout):
        view = op.args["view"]
        placement = planned_views[view]
        center, scale = layout[view]
        options = {key: value for key, value in op.args.items() if key not in {"expected_ordinate", "expected_pitch", "drawing"}}
        for key in ("p1", "p2", "at"):
            options[key] = [actual + (value - planned) * scale / placement.scale for actual, value, planned
                            in zip(center, options[key], placement.origin_on_sheet, strict=True)]
        return options

    def _reissue_plate_pitches(self, args, annotations, operations, views, baseline):
        from .plate_drawing import check_pitch, pitch_binding

        retained, missing = [], []
        existing = {binding: native_id for native_id, binding in baseline.pitches.items()}
        for op in operations:
            association = op.args["expected_pitch"]
            view = op.args["view"]
            native_id = existing.get(pitch_binding(association, view))
            if native_id is not None:
                try:
                    check_pitch(annotations["dimensions"], native_id, view, association)
                except ValueError:
                    pass
                else:
                    retained.append((native_id, association, view))
                    continue
            missing.append(op)
        used = {native_id for native_id, _, _ in retained}
        for native_id in sorted(baseline.pitches.keys() - used):
            self.tk.call("drw.delete_plate_pitch", **args, view=baseline.pitches[native_id][2], id=native_id)
        for op in missing:
            response = self.tk.call("drw.dim", **args, **self._plate_dimension_options(op, views, baseline.layout))
            native_id = response.get("id")
            if type(native_id) is not int or native_id < 0 or native_id in used:
                raise ValueError(f"Creo did not create a distinct native pitch for {op.ref}")
            used.add(native_id)
            retained.append((native_id, op.args["expected_pitch"], op.args["view"]))
        return retained

    def _verify_plate_reissue(self, name, baseline, changed, pitches):
        from .plate_drawing import check_ordinate, check_pitch, ordinate_metadata, pitch_binding, pitch_metadata

        current = self._drawing_details(name)
        expected = {native_id: [(association["axis"], control, view) for control in association["members"]]
                    for native_id, association, view in changed}
        expected_pitches = {native_id: pitch_binding(association, view) for native_id, association, view in pitches}
        params = revision.parameters(self.c, name)
        if ordinate_metadata(params) != expected or pitch_metadata(params) != expected_pitches:
            raise ValueError("Creo plate drawing lost its revised hole location associations")
        self._verify_drawing_ordinate_ownership(current, expected)
        self._verify_drawing_callout_annotations(current)
        for native_id, association, view in changed:
            check_ordinate(current["dimensions"], native_id, view, association["value"])
        for native_id, association, view in pitches:
            check_pitch(current["dimensions"], native_id, view, association)
        state = self.tk.call("drw.readback", drawing=Path(name).stem)
        views, dimensions, notes, tables, _ = revision.content(state, current, None)
        baseline_views, old_dims, old_notes, old_tables, _ = baseline.content
        def protected(rows, ordinates, linear):
            return [dim for dim in rows if not (dim["kind"] == "ordinate" and dim["id"] in ordinates
                    or dim["kind"] == "linear" and dim["id"] in linear and dim.get("drawing_owned"))]

        if (views != baseline_views or protected(dimensions, expected, expected_pitches) != protected(old_dims, baseline.bindings, baseline.pitches)
                or notes != old_notes or tables != old_tables
                or self._plate_layout(name, baseline.layout) != baseline.layout):
            raise ValueError("Creo reissue changed unrelated native views, dimensions, notes, or tables")
        return {"dims": state["dims"], "managed": {dim["id"]: (dim["name"], dim["view"]) for dim in dimensions
                                                     if dim["id"] in expected or dim["id"] in expected_pitches}}

    @staticmethod
    def _verify_drawing_ordinate_ownership(annotations, bindings):
        owned = {dim["id"] for dim in annotations["dimensions"] if dim["kind"] == "ordinate" and dim.get("drawing_owned")}
        if not bindings.keys() <= owned:
            raise ValueError("Creo hole coordinate dimensions must be stored in the drawing; use create_drawing_dims_only=yes")

    def export(self, path: Path, fmt: str, out: Path) -> Path:
        signatures = {"step": b"ISO-10303-21;", "pdf": b"%PDF-"}
        if fmt not in signatures:
            raise CadError(CAPABILITY_UNSUPPORTED, f"export {fmt} not supported for Creo")
        name = self.editor.open(path, display=False)
        try:
            self.editor.verify_shaft(name)
            self.editor.verify_plate(name)
            if creo_kind(path) == "drawing":
                self._verify_native_annotation_references(name)
                self._drawing_details(name, shaft_only=True)
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo export verification failed for {path}: {exc}") from exc
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="cadmcp-creo-", dir=out.parent.resolve()) as scratch:
            # CREOSON normalizes the STEP extension to .stp.
            extension = ".stp" if fmt == "step" else ".pdf"
            staging = Path(scratch) / out.with_suffix(extension).name
            args = {"file_": name, "dirname": scratch, "filename": staging.name}
            if fmt == "step":
                self.c.interface_export_file("STEP", **args)
            else:
                self.c.interface_export_pdf(**args)
            signature = signatures[fmt]
            if staging.is_file():
                with staging.open("rb") as result:
                    valid = result.read(len(signature)) == signature and bool(result.read(1))
            else:
                valid = False
            if not valid:
                raise CadError(NATIVE_ERROR, f"Creo did not create a valid {fmt} export for {path}")
            staging.replace(out)
        return out

    def export_working_pdf(self, drawing, out, preload, references):
        if self.tk is not None:
            files = {drawing, *preload, *references} | {child for children in references.values() for child in children}
            self._require_saved_measurement_documents(files, self.editor.session_models(), operation="出图")

        with self._loaded_document(drawing, preload):
            return export_verified_pdf(drawing, references, self._load_active_references,
                                       lambda: self.export(drawing, "pdf", out), label="working")

    def _load_active_references(self, document):
        name = self.editor.open(document, display=False)
        if creo_kind(document) != "drawing" and self.c.file_open_errors(file_=name):
            raise CadError(NATIVE_ERROR, f"Creo reported retrieval errors for {document}")
        return self.editor.resolved_references(name, active_only=True)

    @contextmanager
    def _loaded_document(self, path: Path, preload: tuple[Path, ...] = ()):
        before = self.editor.session_models()
        previous_dir = self.c.creo_pwd()
        try:
            for document in preload:
                self.editor.open(document, display=False)
            yield self.editor.open(path, display=False)
        finally:
            try:
                opened = self.editor.session_models()
                self._unload_release_models([opened[key] for key in opened.keys() - before.keys()])
            finally:
                self.c.creo_cd(previous_dir)

    def drawing_annotation_references(self, path: Path, preload: tuple[Path, ...] = ()) -> list[dict] | None:
        if self.tk is None:
            return None
        try:
            with self._loaded_document(path, preload) as name:
                items = self._annotation_references(name)
                if items is not None:
                    annotation_index(items)
                return items
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not read drawing annotation references for {path}: {exc}") from exc

    def read_published_drawing_layout(self, drawing: Path, references: set[Path]) -> dict[str, Any]:
        if self.tk is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo native drawing layout requires Toolkit")
        self._require_cold_release_files(self.editor.session_models(), {drawing})
        with self._release_drawing(drawing, references) as name:
            if len(self._drawing_pdf_sheets(name)) != 1:
                raise ValueError("native view layout verification requires one Creo drawing sheet")
            views = [view if isinstance(view, str) else view.get("name") or view.get("view")
                     for view in self.c.drawing_list_views(drawing=name) or ()]
            state = self.tk.call("drw.readback", drawing=Path(name).stem, layout_views=views)
            if "sheet_size_mm" not in state or "view_outlines_mm" not in state:
                raise CadError(CAPABILITY_UNSUPPORTED, "Creo Toolkit did not return native sheet and view outlines",
                               hint="Rebuild and deploy the current Creo Toolkit plugin")
            outlines = state["view_outlines_mm"]
            if len(views) != len(outlines) or set(views) != outlines.keys():
                raise ValueError("Creo did not measure every native drawing view")
            return {"sheet_size_mm": state["sheet_size_mm"],
                    "projection": self.tk.call("drw.projection", drawing=Path(name).stem)["projection"],
                    "views": [{"name": view, "outline_mm": outlines[view]} for view in views]}

    def drawing_pdf_sheets(self, path: Path) -> tuple[tuple[float, float] | None, ...]:
        try:
            with self._loaded_document(path) as name:
                return self._drawing_pdf_sheets(name)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Creo could not read drawing sheets for {path}: {exc}") from exc

    def _drawing_pdf_sheets(self, name: str) -> tuple[tuple[float, float] | None, ...]:
        if self.tk is not None:
            try:
                result = self.tk.call("drw.sheet_sizes", drawing=Path(name).stem)
            except ToolkitError as exc:
                if exc.code != "UNKNOWN_CMD":
                    raise
            else:
                return drawing_sheet_sizes(result["sheet_sizes_mm"])
        count = self.c.drawing_get_num_sheets(drawing=name)
        if type(count) is not int or count < 1:
            raise ValueError(f"invalid drawing sheet count {count!r}")
        return (None,) * count

    def _require_cold_release_files(self, before, files):
        names = {document_name(file.name).casefold() for file in files}
        open_paths = {loaded for key in names & before.keys() if (loaded := resident_file(
            self.c.file_get_fileinfo(file_=before[key]) or {}, before[key])) is not None}
        require_cold_export(open_paths, files)

    def export_published(self, path: Path, fmt: str, out: Path, release: Path,
                         references: dict[Path, set[Path]]) -> Path:
        before = self.editor.session_models()
        previous_dir = self.c.creo_pwd()
        self._require_cold_release_files(before, published_export_files(path, release, references, include_external=True))

        try:
            if fmt == "pdf" and path in references:
                output, _ = export_verified_pdf(path, references, self._load_active_references,
                                                lambda: self.export(path, fmt, out), label="published")
                return output
            verify_published_references(path, references, self._load_active_references)
            return self.export(path, fmt, out)
        except CadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo could not export the published document {path}: {exc}") from exc
        finally:
            try:
                opened = self.editor.session_models()
                self._unload_release_models([opened[key] for key in opened.keys() - before.keys()])
            finally:
                self.c.creo_cd(previous_dir)
